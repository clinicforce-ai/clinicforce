"""Only complete exact manager reads may establish same-day receipt reuse."""
import asyncio
import copy
from unittest.mock import AsyncMock

import httpx
import pytest

from app.insurance import prebooking, prebooking_transaction_lookup as lookup, stedi

DAY = '2026-12-21'
DETAILS = {'member_id': 'ABC123456789', 'birth_date': '1980-01-01',
           'given_name': 'Jane', 'family_name': 'Example', 'relationship': 'self'}
PAYER = {'stediId': 'ROUTE', 'primaryPayerId': 'PAYER'}
PROVIDER = {'npi': '1234567893'}
BODY = prebooking.request_body(DETAILS, PAYER, PROVIDER, service_date=DAY)
CLIENT = stedi.Client(stedi.Settings('production', 'synthetic-key'))


def response(check_id):
    return {'id': check_id, 'payerId': 'PAYER', 'provider': PROVIDER,
            'subscriber': BODY['subscriber'], 'plans': [{}]}


def install_manager(monkeypatch, requests, responses=None, *, repeated_token=False, member_id=DETAILS["member_id"]):
    responses = responses or {receipt: response(receipt) for receipt in requests}
    calls = []
    original = httpx.AsyncClient

    def handler(request):
        assert request.method == 'GET'
        calls.append(request)
        if request.url.path.endswith('/eligibility-checks'):
            rows = [{'id': receipt, 'provider': PROVIDER,
                     'subscriberMemberId': member_id, 'submittedAt': f'{DAY}T17:00:00Z'}
                    for receipt in requests]
            return httpx.Response(200, json={'items': rows, **({'nextPageToken': 'same'} if repeated_token else {})})
        check_id = request.url.path.split('/')[-3]
        document = requests[check_id] if request.url.path.endswith('/request') else responses[check_id]
        return httpx.Response(200, json={'document': document})

    monkeypatch.setattr(lookup.httpx, 'AsyncClient', lambda **options: original(transport=httpx.MockTransport(handler), **options))
    return calls


@pytest.mark.parametrize('scope', ['exact', 'implicit_same_day', 'other_day', 'range', 'service', 'qualifier', 'name', 'relationship', 'provider'])
def test_retained_exact_keeps_original_request_scope(monkeypatch, scope):
    original = copy.deepcopy(BODY)
    if scope == 'implicit_same_day':
        original['encounter'].pop('dates')
    elif scope == 'other_day':
        original['encounter']['dates']['service']['start'] = '2026-12-20'
    elif scope == 'range':
        original['encounter']['dates']['service']['end'] = '2026-12-22'
    elif scope == 'service':
        original['encounter']['services'][0]['value'] = '98'
    elif scope == 'qualifier':
        original['encounter']['placeOfService'] = {'code': '10'}
    elif scope == 'name':
        original['subscriber']['name']['person']['firstName'] = 'Other'
    elif scope == 'relationship':
        original['dependent'] = copy.deepcopy(original['subscriber'])
    elif scope == 'provider':
        original['provider'] = {'npi': '9999999999'}
    install_manager(monkeypatch, {'ec_test': original})
    actual = asyncio.run(lookup.retained_exact(CLIENT, BODY, day=DAY))
    assert bool(actual) == (scope in {'exact', 'implicit_same_day'})


def test_retained_exact_requires_complete_scan_and_preserves_conflicts(monkeypatch):
    requests = {'ec_first': BODY, 'ec_second': BODY}
    result = response('ec_second')
    result['plans'] = [{'different': True}]
    install_manager(monkeypatch, requests, {'ec_first': response('ec_first'), 'ec_second': result})
    receipts = asyncio.run(lookup.retained_exact(CLIENT, BODY, day=DAY))
    assert len(receipts) == 2
    assert asyncio.run(lookup.retained_general(CLIENT, BODY, DETAILS, PAYER, DAY, timeout=2))['outcome'] == 'retained_receipt_conflict'


def test_repeated_manager_token_never_establishes_uniqueness(monkeypatch):
    install_manager(monkeypatch, {'ec_test': BODY}, repeated_token=True)
    assert asyncio.run(lookup.retained_exact(CLIENT, BODY, day=DAY)) is None


def test_general_check_reaches_journaled_exact_receipt_without_a_post(monkeypatch):
    from app.insurance import prebooking_recovery, prebooking_runtime

    install_manager(monkeypatch, {'ec_test': BODY})
    monkeypatch.setattr(CLIENT, 'check', AsyncMock(side_effect=AssertionError('Unexpected payer POST')))
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, practice_id='practice', budget_seconds=60))
    try:
        ids = []
        _, reply = asyncio.run(prebooking_recovery.general_check(CLIENT, DETAILS.copy(), PAYER,
            PROVIDER['npi'], None, 'synthetic-key', DAY, ids))
        assert reply['submission_state'] == 'reconciled'
        assert ids == ['ec_test']
        CLIENT.check.assert_not_called()
    finally:
        prebooking_runtime.current.reset(token)


def traced_response(receipt, control, *, amount='60', service_date=DAY):
    value = response(receipt)
    value['meta'] = {'traceId': f'TRACE{control}', 'outboundTraceId': f'SEND{control}',
                     'subscriberTraceNumbers': [{'referenceIdentification': f'PAYER{control}',
                         'originatingCompanyIdentifier': 'PAYERID', 'type': 'CURRENT_TRANSACTION'}]}
    value['controlNumber'] = control
    value['x12'] = (
        f'ST*271*{control}~BHT*0022*11*TRACE{control}*20261221*120{control}~'
        'HL*1**20*1~NM1*PR*2*EXAMPLE*****PI*PAYER~'
        'HL*2*1*21*1~NM1*1P*2*PROVIDER*****XX*1234567893~'
        f'HL*3*2*22*0~TRN*2*PAYER{control}*PAYERID~'
        'NM1*IL*1*EXAMPLE*JANE****MI*ABC123456789~DMG*D8*19800101~'
        f'EB*B*IND*98***27*{amount}~DTP*472*D8*{service_date.replace("-", "")}~SE*12*{control}~')
    return value


def test_exact_271_equivalence_ignores_only_transport_trace(monkeypatch):
    from app.insurance import prebooking_patient_route

    first, second = traced_response('ec_first', '0001'), traced_response('ec_second', '0002')
    install_manager(monkeypatch, {'ec_first': BODY, 'ec_second': BODY}, {'ec_first': first, 'ec_second': second})
    result = asyncio.run(lookup.retained_general(CLIENT, BODY, DETAILS, PAYER, DAY, timeout=2))
    assert result['submission_state'] == 'reconciled' and result['payload'] == first
    assert prebooking_patient_route._same_coverage_responses([{'payload': first}, {'payload': second}])


@pytest.mark.parametrize('difference', ['financial', 'clinical_date', 'metadata', 'payer_origin', 'warning'])
def test_material_conflict_between_exact_receipts_is_a_visible_hold(monkeypatch, difference):
    first, second = traced_response('ec_first', '0001'), traced_response('ec_second', '0002')
    if difference == 'financial':
        second = traced_response('ec_second', '0002', amount='70')
    elif difference == 'clinical_date':
        second = traced_response('ec_second', '0002', service_date='2026-12-22')
    elif difference == 'metadata':
        second['meta']['unknownClinicalField'] = True
    elif difference == 'payer_origin':
        second['meta']['subscriberTraceNumbers'][0]['originatingCompanyIdentifier'] = 'DIFFERENT'
    else:
        second['warnings'] = [{'code': 'response::271::placeholder_prefix'}]
    install_manager(monkeypatch, {'ec_first': BODY, 'ec_second': BODY}, {'ec_first': first, 'ec_second': second})
    result = asyncio.run(lookup.retained_general(CLIENT, BODY, DETAILS, PAYER, DAY, timeout=2))
    assert result['outcome'] == 'retained_receipt_conflict'
    assert result['payload']['code'] == 'retained_receipt_conflict'


def test_envelope_control_dates_only_are_transport_metadata():
    def enveloped(receipt, control, minute):
        value = traced_response(receipt, control)
        interchange = control.zfill(9)
        isa = (f'ISA*00*          *00*          *ZZ*SUBMITTERID    *ZZ*CMS            '
               f'*261221*12{minute}*^*00501*{interchange}*0*P*:~')
        value['x12'] = (isa + f'GS*HB*SUBMITTERID*CMS*20261221*12{minute}*{control}*X*005010X279A1~'
                        + value['x12'] + f'GE*1*{control}~IEA*1*{interchange}~')
        assert len(isa) == 106
        return value
    first, second = enveloped('ec_first', '0001', '00'), enveloped('ec_second', '0002', '05')
    assert lookup.equivalent_receipts([first, second])
    damaged = {**second, 'x12': second['x12'].replace('IEA*1*000000002', 'IEA*1*000000003')}
    assert not lookup.equivalent_receipts([first, damaged])


def test_planned_hets_retains_actual_multi_stc_pos_without_reclassifying_response(monkeypatch):
    from app.insurance import prebooking_payer_selection, prebooking_recovery, prebooking_runtime

    payer = {'stediId': 'JDNSN', 'primaryPayerId': 'CMS'}
    from app.insurance import stedi_payers
    monkeypatch.setattr(stedi_payers, 'eligibility_enrolled', AsyncMock(return_value=True))
    details = dict(DETAILS, member_id='1AA2DD3CC45')
    scope = prebooking_payer_selection.hets_visit_scope(
        [{'code': '99213', 'confirmed': True}, {'code': '11104', 'confirmed': True}],
        {'status': 'verified', 'place_of_service': '11'}, provisional=False)
    details['_prebooking_hets_visit_scope'] = scope
    requested = prebooking.request_body(details, payer, PROVIDER, service_date=DAY)
    prior = copy.deepcopy(requested)
    prior['encounter']['services'] = [{'system': 'STC', 'value': code} for code in ('2', '98', '30')]
    prior['encounter']['placeOfService'] = {'code': '11'}
    payload = {'id': 'ec_multi', 'payerId': 'CMS', 'provider': PROVIDER,
               'subscriber': requested['subscriber'], 'plans': [{'benefits': {'statuses': [
                   {'status': 'ACTIVE_COVERAGE', 'insuranceType': 'MEDICARE_PART_B',
                    'service': {'system': 'STC', 'value': '30'}}]}}]}
    install_manager(monkeypatch, {'ec_multi': prior}, {'ec_multi': payload}, member_id=details['member_id'])
    monkeypatch.setattr(CLIENT, 'check', AsyncMock(side_effect=AssertionError('Unexpected payer POST')))
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, practice_id='practice', budget_seconds=60))
    try:
        ids = []
        _, reply = asyncio.run(prebooking_recovery.general_check(CLIENT, details, payer, None, PROVIDER['npi'],
            'synthetic-key', DAY, ids))
        assert reply['submission_state'] == 'reconciled' and reply['payload'] == payload
        assert reply['retained_request_scope'] == scope
        assert ids == ['ec_multi']
        CLIENT.check.assert_not_called()
    finally:
        prebooking_runtime.current.reset(token)


def test_hets_scope_requires_confirmed_categories_and_verified_setting():
    from app.insurance import prebooking_payer_selection
    context = {'status': 'verified', 'place_of_service': '11'}
    assert prebooking_payer_selection.hets_visit_scope([], context, provisional=False) is None
    assert prebooking_payer_selection.hets_visit_scope([{'code': '99213', 'confirmed': False}], context, provisional=False) is None
    assert prebooking_payer_selection.hets_visit_scope([{'code': '99213', 'confirmed': True}], context, provisional=True) is None
    assert prebooking_payer_selection.hets_visit_scope([{'code': '99213', 'confirmed': True}], {}, provisional=False) is None


@pytest.mark.parametrize('scope_mismatch', ['unplanned_service', 'different_pos', 'extra_qualifier'])
def test_planned_hets_scope_does_not_broaden_retained_request(monkeypatch, scope_mismatch):
    prior = copy.deepcopy(BODY)
    prior['encounter']['services'] = [{'system': 'STC', 'value': code} for code in ('98', '30')]
    prior['encounter']['placeOfService'] = {'code': '11'}
    if scope_mismatch == 'unplanned_service':
        prior['encounter']['services'].append({'system': 'STC', 'value': '2'})
    elif scope_mismatch == 'different_pos':
        prior['encounter']['placeOfService']['code'] = '10'
    else:
        prior['encounter']['diagnoses'] = [{'system': 'ICD10', 'value': 'SYNTHETIC'}]
    install_manager(monkeypatch, {'ec_test': prior})
    assert asyncio.run(lookup.retained_exact(CLIENT, BODY, day=DAY,
        planned_visit={'service_types': ['30', '98'], 'pos': '11'})) == []


def test_booked_hets_receipt_cannot_hide_conflict_between_independent_general_receipts(monkeypatch):
    from app.insurance import prebooking_runtime

    payer = {'stediId': 'JDNSN', 'primaryPayerId': 'CMS'}
    details = dict(DETAILS, member_id='1AA2DD3CC45',
                   _prebooking_hets_visit_scope={'service_types': ['30', '98'], 'pos': '11'})
    general = prebooking.request_body(details, payer, PROVIDER, service_date=DAY)
    booked = copy.deepcopy(general)
    booked['encounter']['services'] = [{'system': 'STC', 'value': code} for code in ('98', '30')]
    booked['encounter']['placeOfService'] = {'code': '11'}
    active = {'payerId': 'CMS', 'provider': PROVIDER, 'subscriber': general['subscriber'],
              'plans': [{'benefits': {'statuses': [{'status': 'ACTIVE_COVERAGE',
                  'insuranceType': 'MEDICARE_PART_B', 'service': {'system': 'STC', 'value': '30'}}]}}]}
    responses = {'ec_booked': {**active, 'id': 'ec_booked'},
                 'ec_general1': {**active, 'id': 'ec_general1'},
                 'ec_general2': {**active, 'id': 'ec_general2', 'plans': [{'conflicting': True}]}}
    install_manager(monkeypatch, {'ec_booked': booked, 'ec_general1': general, 'ec_general2': general},
                    responses, member_id=details['member_id'])
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, practice_id='practice', budget_seconds=60))
    try:
        result = asyncio.run(lookup.retained_hets_visit(CLIENT, details, payer, PROVIDER, DAY))
        assert result['outcome'] == 'retained_receipt_conflict'
        assert result['receipt_ids'] == ['ec_general1', 'ec_general2']
    finally:
        prebooking_runtime.current.reset(token)


def test_retained_category_and_cpt_reuse_completed_general_history(monkeypatch):
    from app.insurance import prebooking_recovery, prebooking_runtime
    category = prebooking.request_body(DETAILS, PAYER, PROVIDER, service_type='98', service_date=DAY)
    cpt = copy.deepcopy(category)
    cpt['encounter']['services'] = [{'system': 'CPT', 'value': '99213'}]
    cpt['encounter']['placeOfService'] = {'code': '11'}
    calls = install_manager(monkeypatch, {'ec_general': BODY, 'ec_category': category, 'ec_procedure': cpt})
    monkeypatch.setattr(CLIENT, 'check', AsyncMock(side_effect=AssertionError('Unexpected payer POST')))
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, practice_id='practice', budget_seconds=60))
    async def run():
        ids = []
        for scope, expected in [({}, 'ec_general'), ({'category': '98'}, 'ec_category'),
                ({'category': '98', 'procedure': {'code': '99213'}, 'pos': '11'}, 'ec_procedure')]:
            actual = await prebooking_recovery.check(CLIENT, DETAILS.copy(), PAYER, PROVIDER, DAY, ids, **scope)
            assert actual['submission_state'] == 'reconciled'
            assert actual['payload']['id'] == expected
        assert ids == ['ec_general', 'ec_category', 'ec_procedure']
    try:
        asyncio.run(run())
        assert sum(call.url.path.endswith('/eligibility-checks') for call in calls) == 1
        CLIENT.check.assert_not_called()
    finally:
        prebooking_runtime.current.reset(token)


def test_exact_targeted_conflict_is_not_replaced_by_broad_category(monkeypatch):
    from app.insurance import prebooking_financial_tools, prebooking_recovery, prebooking_runtime
    target = prebooking.request_body(DETAILS, PAYER, PROVIDER, service_type='98', service_date=DAY)
    responses = {name: response(name) for name in ('ec_target1', 'ec_target2')}
    responses['ec_target2']['plans'] = [{'different': True}]
    install_manager(monkeypatch, {name: target for name in responses}, responses)
    monkeypatch.setattr(CLIENT, 'check', AsyncMock(side_effect=AssertionError('Unexpected paid inquiry')))
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, practice_id='practice', budget_seconds=60))
    try:
        ids = []
        reply = asyncio.run(prebooking_recovery.check(CLIENT, DETAILS.copy(), PAYER, PROVIDER, DAY, ids, category='98'))
        assert reply['outcome'] == 'retained_receipt_conflict'
        assert set(ids) == set(responses)
        evidence, _ = prebooking_financial_tools.observe_reply(reply, 'targeted_category_inquiry', {}, {},
            DETAILS, PAYER, PROVIDER['npi'], set(), '98')
        assert prebooking_financial_tools.unresolved_scope({'98', '73'}, {'98', '73'}, evidence) == {'98'}
        CLIENT.check.assert_not_called()
    finally:
        prebooking_runtime.current.reset(token)


def test_retained_cpt_different_pos_does_not_reuse(monkeypatch):
    from app.insurance import prebooking_recovery, prebooking_runtime
    target = prebooking.request_body(DETAILS, PAYER, PROVIDER, service_type='98', service_date=DAY)
    target['encounter']['services'] = [{'system': 'CPT', 'value': '99213'}]
    target['encounter']['placeOfService'] = {'code': '11'}
    install_manager(monkeypatch, {'ec_other_pos': target})
    fallback = AsyncMock(return_value={'outcome': 'unavailable', 'submission_state': 'unsubmitted'})
    monkeypatch.setattr(CLIENT, 'check', fallback)
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, practice_id='practice', budget_seconds=60))
    try:
        ids = []
        asyncio.run(prebooking_recovery.check(CLIENT, DETAILS.copy(), PAYER, PROVIDER, DAY, ids,
            category='98', procedure={'code': '99213'}, pos='22'))
        assert ids == []
        fallback.assert_awaited_once()
    finally:
        prebooking_runtime.current.reset(token)


@pytest.mark.parametrize('code,followup,expected_reuse', [('71', 'C', True), ('73', 'PLEASECORRECTANDRESUBMIT', True), ('42', 'R', False), ('71', 'N', True)])
def test_exact_definitive_identity_rejection_drives_recovery_without_duplicate_post(monkeypatch, code, followup, expected_reuse):
    from app.insurance import prebooking_recovery, prebooking_runtime

    entered = {**DETAILS, 'given_name': '', 'family_name': ''}
    body = prebooking.request_body(entered, PAYER, PROVIDER, service_date=DAY)
    rejected = {'id': 'ec_rejected', 'payerId': 'PAYER', 'provider': PROVIDER,
                'subscriber': body['subscriber'], 'errors': [{'code': code, 'location': 'SUBSCRIBER', 'followupAction': followup}]}
    install_manager(monkeypatch, {'ec_rejected': body}, {'ec_rejected': rejected})
    new_call = AsyncMock(return_value={'outcome': 'complete', 'payload': {'id': 'ec_fresh'}})
    monkeypatch.setattr(CLIENT, 'check', new_call)
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, practice_id='practice', budget_seconds=60))
    try:
        ids = []
        _, reply = asyncio.run(prebooking_recovery.general_check(CLIENT, entered, PAYER,
            PROVIDER['npi'], None, 'synthetic-key', DAY, ids))
        if expected_reuse:
            assert reply['submission_state'] == 'reconciled' and ids == ['ec_rejected']
            assert prebooking.evaluate(reply['payload'], entered, DAY)['status'] == 'payer_rejected'
            new_call.assert_not_awaited()
        else:
            new_call.assert_awaited_once()
        # The positive financial/routing reuse entry point must still reject the rejected evidence.
        assert asyncio.run(lookup.retained_general(CLIENT, body, entered, PAYER, DAY, timeout=2)) is None
    finally:
        prebooking_runtime.current.reset(token)


@pytest.mark.parametrize("change", ["none", "different_person", "wrong_provider", "different_pos",
                                    "unrelated_service", "different_date", "unknown_qualifier"])
def test_prebooking_reuses_scoped_office_receipt_only_for_the_same_visit(monkeypatch, change):
    from app.insurance import prebooking_payer_selection, prebooking_recovery, prebooking_runtime

    scope = prebooking_payer_selection.office_visit_scope(
        [{'code': '99213', 'confirmed': True, 'units': 1}], {'status': 'verified', 'place_of_service': '11'},
        provisional=False)
    details = {**DETAILS, '_prebooking_office_visit_scope': scope}
    original = copy.deepcopy(BODY)
    original['encounter'].update(services=[{'system': 'STC', 'value': '98'}], placeOfService={'code': '11'})
    returned = copy.deepcopy(response('ec_office'))
    returned['plans'] = [{'name': 'Example PPO', 'benefits': {'statuses': [
        {'service': {'system': 'STC', 'value': '30'}, 'status': 'ACTIVE_COVERAGE'}]}}]
    if change == 'different_person':
        returned['subscriber']['name']['person']['firstName'] = 'Other'
    if change == 'wrong_provider':
        returned['provider'] = {'npi': '9999999999'}
    if change == 'different_pos':
        original['encounter']['placeOfService']['code'] = '10'
    if change == 'unrelated_service':
        original['encounter']['services'][0]['value'] = '73'
    if change == 'different_date':
        original['encounter']['dates']['service']['start'] = '2026-12-20'
    if change == 'unknown_qualifier':
        original['subscriber']['additionalInformation'] = {'groupNumber': 'unverified'}
    install_manager(monkeypatch, {'ec_office': original}, {'ec_office': returned})
    check = AsyncMock(return_value={'outcome': 'missing'})
    monkeypatch.setattr(prebooking_recovery, 'check', check)
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, practice_id='practice', budget_seconds=60))
    try:
        _, result = asyncio.run(prebooking_recovery.general_check(
            CLIENT, details, PAYER, PROVIDER['npi'], None, 'synthetic-key', DAY, []))
    finally:
        prebooking_runtime.current.reset(token)
    if change == 'none':
        assert result['outcome'] == 'complete' and result['payload']['id'] == 'ec_office'
        check.assert_not_awaited()
    else:
        assert result['outcome'] == 'missing'


@pytest.mark.parametrize('state,accepted', [('TX', True), ('NY', False)])
def test_returned_address_change_requires_exact_member_and_same_city_and_state(state, accepted):
    original = copy.deepcopy(BODY)
    original['subscriber'].update(gender='F', address={'state': 'TX', 'city': 'Example', 'addressLine1': '1 Main'})
    reply = copy.deepcopy(response('ec_office'))
    reply['subscriber'].update(gender='F', address={'state': state, 'city': 'Example', 'addressLine1': '2 Main'})
    reply['plans'] = [{'name': 'Example PPO', 'benefits': {'statuses': [
        {'service': {'system': 'STC', 'value': '30'}, 'status': 'ACTIVE_COVERAGE'}]}}]
    assert lookup._corroborated_office_receipt(original, reply, DAY) is accepted
    assert bool(reply.get('_prebooking_registration_address_changed')) is accepted
    reply['subscriber']['dateOfBirth'] = '1981-01-01'
    assert not lookup._corroborated_office_receipt(original, reply, DAY)


def test_bound_office_receipt_already_answers_the_service_inquiry():
    from app.insurance import prebooking_evidence, prebooking_payer_selection

    lines = [{'code': '99213', 'confirmed': True, 'units': 1}]
    context = {'status': 'verified', 'place_of_service': '11'}
    scope = prebooking_payer_selection.office_visit_scope(lines, context, provisional=False)
    payload = copy.deepcopy(response('ec_office'))
    payload['plans'] = [{'name': 'Example PPO', 'benefits': {'statuses': [
        {'service': {'system': 'STC', 'value': service}, 'status': 'ACTIVE_COVERAGE',
         'dates': {'service': {'start': DAY}}} for service in ('30', '98')]}}]
    payload['subscriber']['dates'] = {'service': {'start': DAY}}
    prebooking_evidence.reuse_office_category({'retained_request_scope': scope}, payload,
        DETAILS, PAYER, PROVIDER, DAY, lines, context)
    assert payload['_service_payloads']['98']['id'] == 'ec_office'
    assert '_service_payloads' not in payload['_service_payloads']['98']


@pytest.mark.parametrize("group", ["GROUP", "DIFFERENT", None])
def test_office_request_reuses_only_corroborated_group(group):
    original = copy.deepcopy(BODY)
    original['subscriber']['additionalInformation'] = {'groupNumber': 'GROUP'}
    original['encounter'].update(services=[{'system': 'STC', 'value': '98'}], placeOfService={'code': '11'})
    plan = {'service_types': ['30', '98'], 'pos': '11', 'office_only': True}
    assert lookup._planned_request(original, BODY, plan) == original
    reply = copy.deepcopy(response('ec_group'))
    reply['subscriber']['groupNumber'] = group
    reply['plans'] = [{'name': 'Example PPO', 'benefits': {'statuses': [
        {'service': {'system': 'STC', 'value': '30'}, 'status': 'ACTIVE_COVERAGE'}]}}]
    assert lookup._corroborated_office_receipt(original, reply, DAY) is (group == 'GROUP')


@pytest.mark.parametrize("variant", ["current", "past", "mismatch", "uncertain", "no_receipt"])
def test_incomplete_general_check_uses_one_scoped_office_correction(monkeypatch, variant):
    from app.insurance import prebooking_payer_selection, prebooking_recovery

    line = {'code': '99213', 'confirmed': True, 'units': 1}
    scope = prebooking_payer_selection.office_visit_scope(
        [line], {'status': 'verified', 'place_of_service': '11'}, provisional=False)
    details = {**DETAILS, '_prebooking_office_visit_scope': scope}
    prior = copy.deepcopy(response('ec_incomplete'))
    reply = {'outcome': 'complete', 'payload': prior}
    if variant == 'mismatch':
        prior['subscriber']['dateOfBirth'] = '1981-01-01'
    if variant == 'uncertain':
        reply['submission_state'] = 'uncertain'
    if variant == 'no_receipt':
        prior.pop('id')
    fresh = copy.deepcopy(response('ec_scoped'))
    fresh['plans'] = [{'name': 'Example PPO', 'benefits': {'statuses': [
        {'service': {'system': 'STC', 'value': '30'}, 'status': 'ACTIVE_COVERAGE'}]}}]
    check = AsyncMock(return_value={'outcome': 'complete', 'payload': fresh})
    monkeypatch.setattr(prebooking_recovery, "check", check)
    result = asyncio.run(prebooking_payer_selection.correct_incomplete_office(
        CLIENT, details, PAYER, PROVIDER, reply, DAY, '2026-12-22' if variant == 'past' else DAY, DAY, [], [line]))
    if variant == 'current':
        check.assert_awaited_once_with(CLIENT, details, PAYER, PROVIDER, DAY, [], procedure=line, pos='11')
        assert result['payload']['id'] == 'ec_scoped'
    else:
        check.assert_not_awaited()
        assert result is None


@pytest.mark.parametrize("change", [None, "subscriber", "dependent", "middle", "pos"])
def test_category_receipt_with_dependent_preserves_both_people_and_request_scope(change):
    details = {**DETAILS, "relationship": "dependent", "subscriber_given_name": "Alex",
               "subscriber_family_name": "Example", "subscriber_birth_date": "1970-01-01"}
    expected = prebooking.request_body(details, PAYER, PROVIDER, service_date=DAY)
    original = copy.deepcopy(expected)
    original['encounter']['services'] = [{'system': 'STC', 'value': '98'}]
    for field in ('subscriber', 'dependent'):
        original[field]['name']['person']['middleName'] = 'A'
    plan = {'service_types': ['30', '98'], 'pos': '11', 'office_only': True}
    if change == 'pos':
        original['encounter']['placeOfService'] = {'code': '10'}
    scoped = lookup._planned_request(original, expected, plan)
    assert lookup.same_request(original, scoped) is (change != 'pos')
    reply = {**copy.deepcopy(original), 'plans': [{'name': 'Example PPO', 'benefits': {'statuses': [
        {'service': {'system': 'STC', 'value': '30'}, 'status': 'ACTIVE_COVERAGE'}]}}]}
    if change in ('subscriber', 'dependent'):
        reply[change]['name']['person']['firstName'] = 'Different'
    if change == 'middle':
        reply['dependent']['name']['person']['middleName'] = 'B'
    assert lookup._corroborated_office_receipt(original, reply, DAY) is (change in (None, 'pos'))


@pytest.mark.parametrize("specialist,expected", [("35", "complete"), ("45", "retained_receipt_conflict")])
def test_office_receipts_reconcile_shared_specialist_benefit(monkeypatch, specialist, expected):
    from app.insurance import prebooking_runtime

    scope = {"service_types": ["30", "98"], "pos": "11", "office_only": True}
    details = dict(DETAILS, _prebooking_office_visit_scope=scope)
    booked = copy.deepcopy(BODY)
    booked["encounter"]["services"] = [{"system": "STC", "value": code} for code in ("30", "98")]
    booked["encounter"]["placeOfService"] = {"code": "11"}
    targeted = prebooking.request_body(details, PAYER, PROVIDER, service_type="98", service_date=DAY)

    def reply(receipt, amount, extra):
        doc = copy.deepcopy(response(receipt))
        doc["plans"] = [{"name": "Example PPO", "benefits": {
            "statuses": [{"service": {"system": "STC", "value": "30"}, "status": "ACTIVE_COVERAGE"}],
            "coPayment": [{"service": {"system": "STC", "value": "BY"}, "network": {"indicator": "Y"},
                           "coverageLevel": "IND", "amount": amount, "messages": ["Specialist Office Visit"]},
                          *extra]}}]
        return doc

    extra = [{"service": {"system": "STC", "value": "98"}, "network": {"indicator": "Y"},
              "coverageLevel": "IND", "amount": "0", "messages": ["Primary Care Office Visit"]}]
    install_manager(monkeypatch, {"ec_booked": booked, "ec_targeted": targeted},
                    {"ec_booked": reply("ec_booked", "35", extra), "ec_targeted": reply("ec_targeted", specialist, [])})
    token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, practice_id="practice", budget_seconds=60))
    try:
        result = asyncio.run(lookup.retained_hets_visit(CLIENT, details, PAYER, PROVIDER, DAY))
        assert result["outcome"] == expected
        assert set(result["receipt_ids"]) == {"ec_booked", "ec_targeted"}
    finally:
        prebooking_runtime.current.reset(token)
