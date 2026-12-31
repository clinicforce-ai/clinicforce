"""Prospective reference pricing regressions from the protected HPI cohort."""
import pytest

from app.api.routers import commercial_estimator as api
from app.api.routers.commercial_flow import commercial_previsit_rate_fallback as fallback
from app.api.routers.commercial_flow import commercial_previsit_rate_reference as blue
from app.insurance import prebooking_reference_pricing as references


@pytest.fixture
def hpi_cta_scope(monkeypatch):
    """Case 13's known office reference and previously verified public CTA fees."""
    payer = {'id': 'bcbs', 'display_name': 'Blue Cross and Blue Shield of Texas',
             'status': 'staff_guidance_enabled'}
    network = {'id': 'network', 'payer_connection_id': 'bcbs', 'status': 'verified',
               'rendering_npi': '2222222222', 'billing_npi': '1111111111',
               'location_id': 'office', 'place_of_service': '11', 'effective_from': '2026-01-01'}
    profile = {'payer_connection_id': 'bcbs', 'provider_network_id': 'network',
               'status': 'staff_guidance_enabled'}
    monkeypatch.setattr(api.commercial_store, 'list_connections', lambda *_: [payer])
    monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [network])
    monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [profile])
    monkeypatch.setattr(api.commercial_store, 'matching_rates', lambda *_, **__: [
        {'code': '99214', 'modifier': '', 'allowed_cents': 11156,
         'source_reference': 'library:approved-office-reference'}])
    monkeypatch.setattr(references.medicare_fees, 'benchmark', lambda *_: None)
    monkeypatch.setattr(references.prebooking_cash, 'quote', lambda *_, **__: None)
    selected = [{'id': code + ':0', 'code': code, 'units': 1, 'modifiers': []}
                for code in ('99214', '70496', '70498')]
    inputs = {'service_date': '2026-12-18', 'rendering_provider': {'npi': '2222222222'},
              'place_of_service': '11'}
    source = {'prebooking': True, 'payer_plan_bound': True, 'location_id': 'office',
              'billing_provider': {'npi': '1111111111'}}
    return selected, inputs, source


def test_hpi_cta_approved_reference_reaches_prospective_calculator(hpi_cta_scope):
    selected, inputs, source = hpi_cta_scope
    rates = []
    rules = {'provider_npi_conflict': False}
    fallback.apply_missing_commercial_rates(selected, rates, rules, [],
        {'network_status': 'out_of_network', 'network_source': 'payer_participation_message'},
        source, inputs, 'primary', 'Health Plans Incorporated', False)
    assert [(row['code'], row['allowed_cents'], row['basis']) for row in rates] == [
        ('99214', 11156, 'bcbstx_rate_fallback'),
        ('70496', 22719, 'bcbstx_published_reference'),
        ('70498', 22693, 'bcbstx_published_reference')]
    assert all(row['source_reference'] == blue.BCBSTX_2026_OTHER_CODES_SOURCE for row in rates[1:])
    assert rules['allow_out_of_network_reference'] is True


def test_exact_payer_allowance_precedes_published_reference(hpi_cta_scope):
    selected, inputs, source = hpi_cta_scope
    payer_rate = {'id': 'exact-payer-quote', 'line_id': '70496:0', 'code': '70496',
                  'allowed_cents': 17701, 'basis': 'payer_out_of_network', 'modifier': '',
                  'units': 1, 'source_reference': 'synthetic-exact-quote'}
    rates = [payer_rate]
    fallback.apply_missing_commercial_rates(selected, rates, {'provider_npi_conflict': False}, [],
        {'network_status': 'out_of_network', 'network_source': 'payer_participation_message'}, source,
        inputs, 'primary', 'Health Plans Incorporated', False)
    assert rates[0] == payer_rate
    assert [(row['code'], row['allowed_cents'], row['basis']) for row in rates[1:]] == [
        ('99214', 11156, 'bcbstx_rate_fallback'), ('70498', 22693, 'bcbstx_published_reference')]


def test_hpi_cta_deposit_references_reconcile_without_claiming_oon_allowance(hpi_cta_scope):
    selected, inputs, source = hpi_cta_scope
    quotes, complete = references.references({'payer': 'Health Plans Incorporated', 'place_of_service': '11',
        '_pricing_scope': {'inputs': inputs, 'source': source}}, 'primary', inputs['service_date'], selected)
    assert complete and sum(row['amount_cents'] for row in quotes) == 56568
    assert [row['basis'] for row in quotes] == ['bcbstx_rate_fallback', 'bcbstx_published_reference', 'bcbstx_published_reference']
    assert all(row['basis'] != 'payer_out_of_network' for row in quotes)


def test_reused_published_price_cannot_override_approved_source_amount(hpi_cta_scope):
    selected, inputs, source = hpi_cta_scope
    head = selected[1]
    quotes, complete = references.references({'payer': 'Health Plans Incorporated', 'place_of_service': '11',
        '_pricing_scope': {'inputs': inputs, 'source': source, 'priced_rows': {head['id']: {**head,
            'allowed_cents': 1, 'unit_allowed_cents': 1, 'allowed_basis': 'bcbstx_published_reference',
            'rate_source': blue.BCBSTX_2026_OTHER_CODES_SOURCE, 'rate_resolution': {'status': 'RESOLVED'}}}}},
        'primary', inputs['service_date'], selected)
    assert complete and sum(row['amount_cents'] for row in quotes) == 56568
    assert quotes[1]['amount_cents'] == 22719 != 1


@pytest.mark.parametrize('change,pos,date', [
    ({'source_reference': 'https://unverified.example/fee'}, '11', '2026-12-18'),
    ({'modifiers': ['26']}, '11', '2026-12-18'),
    ({'unit_reference_cents': 1}, '11', '2026-12-18'),
    ({}, '22', '2026-12-18'),
    ({}, '11', '2026-04-30'),
])
def test_other_codes_reference_does_not_extend_beyond_approved_scope(change, pos, date):
    row = {'code': '70496', 'modifiers': [], 'unit_reference_cents': 22719,
           'source_reference': blue.BCBSTX_2026_OTHER_CODES_SOURCE}
    assert references.blue_cross_reference_basis({**row, **change}, pos, date) is None


@pytest.mark.parametrize('authorized,paid,blocker,qmb,expected', [
    (True, 0, None, False, 4500),
    (True, 1000, None, False, 4500),
    (False, 0, None, False, None),
    (True, 0, 'The payer requires authorization.', False, None),
    (True, 0, None, True, None),
])
def test_independent_office_component_uses_exact_policy_and_same_visit_payments(
        monkeypatch, authorized, paid, blocker, qmb, expected):
    from app.api.routers.staff_flow import staff_prebooking_pricing as pricing
    from app.insurance import prebooking_collection
    from test_collection_guidance import scenario
    from testing.synthetic_policy import COPAY_POLICY

    case = scenario(4500)
    comparison = {'status': 'matched', 'binding': 'synthetic-bound', 'match_version': 2}
    benefits = {**case['benefits'], 'active': True, 'service_date_matches': True,
                'identity': comparison, 'network_status': 'out_of_network',
                'network_source': 'payer_participation_message', 'oop_remaining_cents': 369418,
                'deductible_applies': False, 'deductible_remaining_cents': 0}
    line = case['price_range']['lines'][0]
    line.update(code='99214', allowed_cents=None, allowed_basis=None, calculation=None,
                rate_resolution={'status': 'RATE_UNAVAILABLE'})
    line['benefits'].update(benefits, copay_cents=4500, copay_period='VISIT',
        coinsurance_percent='0', copay_id='office-specialist', reported_options=[
            {'id': 'office-specialist', 'kind': 'copay', 'service_type_code': '98',
             'amount_cents': 4500, 'network': 'OUT_OF_NETWORK', 'time_period': 'VISIT'}])
    price = {**case['price_range'], 'complete': False, 'patient_min_cents': None,
             'patient_max_cents': None, 'lines': [line]}
    policy = {**COPAY_POLICY, 'allow_supported_oon_advance': authorized}
    monkeypatch.setattr(prebooking_collection.commercial_store, 'list_connections', lambda *_: [
        {'stedi_payer_id': 'example', 'rules': {'collection_policy': policy}}])
    selected = [{'id': line['id'], 'code': '99214', 'units': 1},
                {'id': 'head', 'code': '70496', 'units': 1}, {'id': 'neck', 'code': '70498', 'units': 1}]
    review = {'payments': {'reference': 'synthetic-visit-payment', 'amount_cents': paid}}
    estimate = {'collection': {'amount_cents': None}, 'financial_gaps': ['payer_allowance'],
                'collection_blocker': blocker, 'qmb_protected': qmb, '_pricing_scope': {'review': review}}
    calls = []

    def scoped(practice_id, details, context, payer, provider, payload, service_date,
               lines, *, component_review):
        assert lines == selected[:1] and component_review is review
        calls.append(lines)
        collection = prebooking_collection._prospective_collection(practice_id, payer['stediId'], benefits,
            comparison, price, lines, None, False, review=component_review)
        return {'collection': collection}

    monkeypatch.setattr(pricing, '_estimate_from_payer', scoped)
    pricing.apply_independent_office_component(estimate, 'primary', {}, {'place_of_service': '11'}, {'stediId': 'example'},
        {}, {}, '2026-12-18', selected, provisional=False)
    assert estimate['collection']['amount_cents'] == expected
    if expected is not None:
        assert estimate['collection']['basis'] == 'independent_component'
        assert estimate['financial_gaps'] == ['payer_allowance']
    if blocker or qmb:
        assert calls == []


@pytest.mark.parametrize('variant,expected', [
    ('no_financial_rows', 7615), ('paid', 6615), ('pos10_network_no_rate', 7615),
    ('audio_only', None), ('raw_zero', None), ('structured_annual', None), ('additional_conflict', None),
    ('card_conflict', None), ('secondary', None), ('qmb', None), ('oon', None),
    ('uncertain', None), ('missing_raw', None), ('wrong_provider', None), ('adverse_requirement', None),
    ('raw_provider_restriction', None), ('structured_required_authorization', None),
    ('explicit_deferral', None),
])
def test_cigna_home_video_no_value_policy_uses_disclosed_office_reference(hpi_cta_scope, monkeypatch,
                                                                         variant, expected):
    from app.insurance import prebooking_collection
    from testing.synthetic_policy import ADVANCE_POLICY

    _, inputs, source = hpi_cta_scope
    inputs['place_of_service'] = '10'
    inputs['telehealth_modality'] = 'audio_video'
    selected = [{'id': '99213:0', 'code': '99213', 'units': 1, 'modifiers': []}]
    rows = {'99213:0': {**selected[0], 'benefits': {'active': True}, 'conditions': []}}
    monkeypatch.setattr(api.commercial_store, 'matching_rates', lambda *_, **__: [
        {'code': '99213', 'modifier': '', 'allowed_cents': 7615,
         'source_reference': 'library:approved-office-reference'}])
    monkeypatch.setattr(api.commercial_store, 'cigna_clinic_rates', lambda *_, **__: [])
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_:
        {**ADVANCE_POLICY, 'mode': 'defer_to_claim'} if variant == 'explicit_deferral' else {})
    benefits = {'active': True, 'network_status': 'unknown', 'plan_details': {'names': []}}
    comparison = {'status': 'matched', 'binding': 'synthetic-current', 'match_version': 2}
    review = {}
    if variant == 'paid':
        review['payments'] = {'reference': 'verified-visit-payment', 'amount_cents': 1000}
    payload = {'x12': 'ST*271*1~HL*2*1*21*1~NM1*1P*2*CLINIC*****XX*2222222222~'
        'HL*3*2*22*1~EB*1**30~EB*U**30~SE*6*1~',
        'plans': [{'benefits': {'statuses': [{'status': 'ACTIVE_COVERAGE'}]}}]}
    result = {'coverage': {'status': 'active_today'}, 'network_status': 'unknown', 'patient_registration': True,
        'financial_gaps': ['plan_product', 'provider_network', 'cost_sharing', 'deductible', 'out_of_pocket', 'clinic_rate'],
        '_pricing_scope': {'inputs': inputs, 'source': source, 'benefits': benefits,
                           'comparison': comparison, 'review': review, 'priced_rows': rows}}
    recovery = {}
    if variant == 'raw_zero':
        payload['_service_payloads'] = {'98': {**payload, 'x12': payload['x12'] + 'EB*B*IND*98****0~'}}
    elif variant == 'structured_annual':
        payload['plans'][0]['benefits']['deductible'] = [{'amount': 500, 'timePeriod': 'CALENDAR_YEAR'}]
    elif variant == 'additional_conflict':
        # A complete alternate response omitted from the selected benefit
        # rows still prevents claiming that the payer returned no values.
        alternate = {**payload, 'x12': payload['x12'].replace('EB*U**30~', 'EB*B*IND*98****0~')}
        assert references.no_value_reply_disqualifies(alternate, '2222222222')
        payload['_prebooking_additional_financial_conflict'] = True
    elif variant == 'raw_provider_restriction':
        payload['x12'] = payload['x12'].replace('EB*U**30~', 'MSG*Provider is not participating~EB*U**30~')
    elif variant == 'structured_required_authorization':
        payload['plans'][0]['benefits']['statuses'][0]['priorAuthIndicator'] = 'REQUIRED'
    elif variant == 'card_conflict':
        payload['_prebooking_card_financial_conflict'] = True
    elif variant == 'secondary':
        benefits['has_secondary'] = True
    elif variant == 'qmb':
        result['qmb_protected'] = True
    elif variant == 'oon':
        result['network_status'] = 'out_of_network'
    elif variant == 'uncertain':
        recovery['uncertain_submission'] = True
    elif variant == 'missing_raw':
        payload.pop('x12')
    elif variant == 'wrong_provider':
        payload['x12'] = payload['x12'].replace('2222222222', '3333333333')
    elif variant == 'adverse_requirement':
        result['collection_blocker'] = 'The payer requires authorization.'
    elif variant == 'audio_only':
        inputs['telehealth_modality'] = 'audio_only'
    elif variant == 'pos10_network_no_rate':
        network = api.commercial_store.list_networks('primary')[0]
        profile = api.commercial_store.list_profiles('primary')[0]
        monkeypatch.setattr(api.commercial_store, 'list_networks', lambda *_: [
            network, {**network, 'id': 'remote-network', 'place_of_service': '10'}])
        monkeypatch.setattr(api.commercial_store, 'list_profiles', lambda *_: [
            profile, {**profile, 'provider_network_id': 'remote-network'}])
        monkeypatch.setattr(api.commercial_store, 'matching_rates', lambda _, p, n, *a, **kw:
            [{'code': '99213', 'modifier': '', 'allowed_cents': 7615,
              'source_reference': 'library:approved-office-reference'}] if n['place_of_service'] == '11' else [])
    answer = references.cigna_no_value_deposit(result, 'primary', {'stediId': 'example', 'displayName': 'Cigna'},
        '2026-12-18', selected, payload, recovery)
    if expected is None:
        assert answer is None
    else:
        assert answer['amount_cents'] == expected
        assert answer['reference_place_of_service'] == '11'
        assert answer['deposit_lines'][0]['amount_cents'] == 7615
        assert 'POS 11 office fee reference for POS 10' in answer['deposit_lines'][0]['source']


@pytest.mark.parametrize('primary_name,alternate_name,conflict', [
    (None, None, False), ('Cigna PPO', None, False), (None, 'Cigna PPO', False),
    ('Cigna PPO', 'Cigna PPO', False), ('Cigna PPO', 'Cigna OAP', True),
])
def test_no_value_alternate_plan_conflict_preserves_missing_product_recovery(primary_name, alternate_name, conflict):
    from app.insurance import prebooking_financial_tools

    details = {'given_name': 'Pat', 'family_name': 'Example', 'birth_date': '1980-01-01',
               'member_id': 'TEST1234', 'relationship': 'self'}
    payer = {'displayName': 'Cigna', 'stediId': '62308'}
    npi = '2222222222'
    def response(name):
        return {'payerId': '62308', 'provider': {'npi': npi},
                'subscriber': {'memberId': details['member_id'], 'dateOfBirth': details['birth_date'],
                               'name': {'person': {'firstName': 'Pat', 'lastName': 'Example'}}},
                'plans': [{'name': name, 'benefits': {'statuses': [{'status': 'ACTIVE_COVERAGE',
                    'service': {'system': 'STC', 'value': '30'}}]}}],
                'x12': 'ST*271*1~HL*2*1*21*1~NM1*1P*2*CLINIC*****XX*2222222222~'
                       'HL*3*2*22*1~EB*1**30~EB*U**30~SE*6*1~'}
    primary = response(primary_name)
    evidence, _ = prebooking_financial_tools.observe_reply({'outcome': 'complete', 'payload': response(alternate_name)},
        'targeted_service_inquiry', primary, primary, details, payer, npi, set())
    assert bool(evidence.get('_prebooking_additional_financial_conflict')) is conflict


@pytest.mark.parametrize("reason,protected,expected", [
    ("EMG planned plus separate office visit", False, 4500),
    ("EMG planned; CPT 99214 plus nerve testing", False, 4500),
    ("EMG planned", False, 0),
    ("EMG planned plus separate office visit", True, 0),
])
def test_provisional_testing_preserves_only_independently_confirmed_office_copay(monkeypatch, reason, protected, expected):
    from app.api.routers.staff_flow import staff_prebooking_pricing as pricing
    from app.insurance import prebooking_cash

    selected = [{"id": "office", "code": "99214", "units": 1},
                {"id": "ncs", "code": "95907", "units": 1}]
    estimate = {"collection": {"amount_cents": None, "basis": "needs_review", "reason": "Incomplete"},
                "coverage": {"status": "active_today"}, "planning_provisional": True,
                "patient_given_name": "Pat", "patient_family_name": "Example",
                "estimate_status": "conditional", "patient_min_cents": 4500, "patient_max_cents": 9000,
                "network_status": "in_network", "place_of_service": "11", "qmb_protected": protected,
                "financial_gaps": ["cost_sharing"], "_pricing_scope": {"review": {}}, "lines": []}
    calls = []

    def standalone(*args, **kwargs):
        calls.append(args[-1])
        return {"collection": {"amount_cents": 4500, "basis": "office_copay", "reason": "Verified office copay"},
                "network_status": "in_network"}

    monkeypatch.setattr(pricing, "_estimate_from_payer", standalone)
    pricing.apply_independent_office_component(estimate, "practice", {"reason": reason}, {"place_of_service": "11"},
        {"stediId": "example"}, {}, {}, "2026-12-18", selected, provisional=True)
    result = prebooking_cash.finalize(estimate, "practice", {"stediId": "example", "displayName": "Example"},
                                      "2026-12-18", selected)
    assert result["collection"]["amount_cents"] == expected
    if expected:
        assert calls == [selected[:1]]
        assert result["collection"]["basis"] == "independent_component"
        assert result["collection"]["decision"] == "partial"
        assert result["collection"]["estimated_patient_responsibility_cents"] is None
        assert not result.get("patient_question") and not result.get("planning_question")
    else:
        assert not calls


@pytest.mark.parametrize("code,cents", [("95724", 24914), ("95812", 27295), ("95816", 30257)])
def test_2026_eeg_planning_reference(hpi_cta_scope, code, cents):
    _, inputs, source = hpi_cta_scope
    selected = [{"id": code, "code": code, "units": 1, "modifiers": []}]
    rates = []
    fallback.apply_missing_commercial_rates(selected, rates, {"provider_npi_conflict": False}, [],
        {"network_status": "in_network"}, source, inputs, "primary", "Blue Cross and Blue Shield of Texas", False)
    assert [(row["allowed_cents"], row["basis"], row["source_reference"]) for row in rates] == [
        (cents, "bcbstx_published_reference", blue.BCBSTX_2026_OTHER_CODES_SOURCE)]


@pytest.mark.parametrize("day,pos,modifiers", [
    ("2026-04-30", "11", []), ("2027-01-01", "11", []), ("2026-12-31", "22", []),
    ("2026-12-31", "11", ["26"]), ("2026-12-31", "11", ["TC"]),
])
def test_eeg_reference_does_not_cross_date_setting_or_component(day, pos, modifiers):
    row = {"code": "95724", "modifiers": modifiers, "unit_reference_cents": 24914,
           "source_reference": blue.BCBSTX_2026_OTHER_CODES_SOURCE}
    assert references.blue_cross_reference_basis(row, pos, day) is None
