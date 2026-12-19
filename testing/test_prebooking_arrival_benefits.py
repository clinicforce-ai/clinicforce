"""Deidentified benefit-scope regressions from retained prebooking receipts."""
import pytest

from app.insurance import commercial, prebooking_evidence, visit_estimate


@pytest.mark.parametrize('note, specialty, tier, pos, prebooking, expected', [
    ('Specialist', 'Neurology', 'IN_NETWORK', '11', True, True),
    ('Physician office visit PCP', 'Family Medicine', 'IN_NETWORK', '11', True, True),
    ('Specialist', 'Neurology', 'OUT_OF_NETWORK', '11', True, False),
    ('Specialist', 'Family Medicine', 'IN_NETWORK', '11', True, False),
    ('Specialist', 'Neurology', 'IN_NETWORK', '10', True, False),
    ('Specialist', 'Neurology', 'IN_NETWORK', '11', False, False),
    ('Specialist - Applied Behavior Analysis', 'Neurology', 'IN_NETWORK', '11', True, False),
])
def test_named_office_authorization_is_bound_before_collection(note, specialty, tier, pos, prebooking, expected):
    from app.insurance import contract_requirements
    from test_prebooking_financial_agent import DAY, NPI, payer_response

    payload = payer_response('98')
    payload['plans'][0]['benefits']['coPayment'] = [{
        'service': {'system': 'STC', 'value': '98'}, 'coverageLevel': 'INDIVIDUAL',
        'network': {'indicator': tier}, 'timePeriod': 'VISIT', 'amount': '50',
        'messages': [note], 'priorAuthIndicator': 'REQUIRED'}]
    payload['plans'][0]['benefits']['coInsurance'] = [{
        'service': {'system': 'STC', 'value': 'BY'}, 'coverageLevel': 'INDIVIDUAL',
        'network': {'indicator': 'IN_NETWORK'}, 'timePeriod': 'VISIT', 'percent': '0.35'}]
    terms = commercial.normalize_stedi_271(payload, '98', True, procedure_code='99214',
        service_date=DAY, place_of_service=pos, provider_npi=NPI, provider_specialties=[specialty],
        office_service_types=['BY', '98'], visit_context={'prebooking': prebooking})
    assert bool(terms.get('office_authorization_evidence_ids')) is expected
    decision = contract_requirements._payer_evidence({'benefit_source': 'Stedi',
        'identity': {'status': 'matched', 'match_version': 2, 'binding': 'synthetic'},
        'benefits': {'active': True, 'service_date_matches': None},
        'price_range': {'lines': [{'code': '99214', 'benefits': terms}]}},
        'authorization', {'99214'}, {'pos': pos, 'service_date': DAY})
    assert (decision['status'] == 'Required') is expected
    if expected:
        assert decision['sources'][0]['evidence_ids'] == ['plans[0].benefits.coPayment[0]']


def test_cta_uses_retained_mri_cat_scan_cost_share_instead_of_office_terms():
    # CASE-14-R01: the OON MRI/CAT Scan row returns 20%/zero copay;
    # diagnostic medical and diagnostic X-ray return zero coinsurance.
    # A general office visit has a separate $30 copay and $45 specialist copay.
    def row(stc, **fields):
        return {'service': {'system': 'STC', 'value': stc}, 'coverageLevel': 'INDIVIDUAL',
                'network': {'indicator': 'OUT_OF_NETWORK'}, 'timePeriod': 'VISIT', **fields}

    payload = {'plans': [{'benefits': {
        'statuses': [row('30', status='ACTIVE_COVERAGE'), row('62', status='ACTIVE_COVERAGE')],
        'coInsurance': [row('4', percent='0'), row('73', percent='0'),
                        row('62', percent='0.2'), row('98', percent='0')],
        'coPayment': [row('4', amount='0'), row('73', amount='0'),
                      row('62', amount='0'), row('98', amount='30'), row('98', amount='45', messages=['Specialist'])],
    }}]}
    for code in ('70496', '70498'):
        stc = visit_estimate.service_type(code, {})
        assert stc == '62'
        assert prebooking_evidence.inquiry_categories({'code': code}) == {'62'}
        terms = commercial.normalize_stedi_271(payload, stc, False, procedure_code=code,
            provider_out_of_network_verified=True, place_of_service='11', provider_specialties=['Neurology'])
        assert terms['copay_cents'] == 0
        assert terms['coinsurance_percent'] == '20.0'
        assert terms['resolved_service_type'] == '62'


def test_retained_specialist_copay_outcome_floor_uses_actual_household_balances():
    from app.insurance import prebooking_invariants

    # Current case 7: no deductible balance/applicability; the individual and
    # family OOPs both exceed $60 specialist copay and the $76.15 reference.
    terms = {'active': True, 'coverage_level': 'individual', 'network_status': 'in_network',
             'copay_cents': 6000, 'coinsurance_percent': '0', 'copay_period': 'VISIT',
             'copay_id': 'plans[0].benefits.coPayment[0]', 'coinsurance_id': 'plans[0].benefits.coInsurance[0]',
             'oop_balance_scope': 'family_rule_unverified', 'accumulator_evidence': {'oop': {'in_network': {
                 'individual': {'remaining_cents': 430604, 'evidence_ids': ['primary:plans[0].benefits.outOfPocket[3]']},
                 'family': {'remaining_cents': 798315, 'evidence_ids': ['primary:plans[0].benefits.outOfPocket[2]']}}}}}
    line = {'code': '99213', 'units': 1, 'unit_allowed_cents': 7615,
            'allowed_basis': 'bcbstx_rate_fallback', 'rate_id': 'reference'}
    outcome = prebooking_invariants.collection_outcomes(terms, line, {'cost_share': 'payer_returned'})
    assert outcome['minimum_cents'] == 6000
    assert outcome['maximum_cents'] == 7615
    assert outcome['rate_basis'] == 'bcbstx_rate_fallback'
    assert not outcome['invariant']
    assert outcome['benefit_evidence_ids'] == ['plans[0].benefits.coPayment[0]', 'plans[0].benefits.coInsurance[0]',
                                               'primary:plans[0].benefits.outOfPocket[3]', 'primary:plans[0].benefits.outOfPocket[2]']
    # The actual coverage fact remains unknown. No synthetic result overwrites it.
    assert 'deductible_remaining_cents' not in terms
    assert 'oop_remaining_cents' not in terms


def test_retained_oon_specialist_terms_require_actual_rate_or_explicit_reference_permission():
    from app.insurance import prebooking_invariants

    terms = {'active': True, 'coverage_level': 'individual', 'network_status': 'out_of_network',
             'network_source': 'payer_participation_message', 'network_evidence_ids': ['provider'],
             'copay_cents': 4500, 'coinsurance_percent': '0', 'copay_period': 'VISIT',
             'copay_id': 'plans[0].benefits.coPayment[4]', 'coinsurance_id': 'plans[0].benefits.coInsurance[2]',
             'deductible_balance_scope': 'family_rule_unverified', 'oop_balance_scope': 'family_rule_unverified',
             'accumulator_evidence': {'deductible': {'out_of_network': {
                 'individual': {'remaining_cents': 0}, 'family': {'remaining_cents': 12884}}},
                 'oop': {'out_of_network': {'individual': {'remaining_cents': 369418}, 'family': {'remaining_cents': 686078}}}}}
    line = {'code': '99214', 'units': 1, 'unit_allowed_cents': 11156,
            'allowed_basis': 'bcbstx_rate_fallback', 'rate_id': 'reference'}
    rules = {'cost_share': 'payer_returned', 'prospective_accumulators': True}
    assert prebooking_invariants.collection_outcomes(terms, line, rules) is None
    outcome = prebooking_invariants.collection_outcomes(terms, line, {**rules, 'allow_out_of_network_reference': True})
    assert (outcome['minimum_cents'], outcome['maximum_cents']) == (4500, 11156)
    assert outcome['rate_basis'] == 'bcbstx_rate_fallback'
    # This is a reference-based cost-sharing range only, with no collection authority.
    assert not outcome['invariant']


@pytest.mark.parametrize('general_note', [False, True])
def test_uncertain_deductible_prose_is_not_an_automatic_positive_deductible(general_note):
    from test_prebooking_financial_agent import payer_response, DAY, NPI

    payload = payer_response('98')
    benefits = payload['plans'][0]['benefits']
    common = {'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'}}
    office = {**common, 'service': {'system': 'STC', 'value': '98'}, 'timePeriod': 'VISIT',
              'messages': ['Specialist'] if general_note else ['Specialist', 'Deductible not always applicable']}
    general = {**common, 'service': {'system': 'STC', 'value': '30'}, 'timePeriod': 'REMAINING'}
    deductible = {**general, 'amount': '2000'}
    if general_note:
        deductible['messages'] = ['Deductible may or may not apply']
    benefits.update(coPayment=[{**office, 'amount': '60'}], coInsurance=[{**office, 'percent': '0'}],
                    deductible=[deductible], outOfPocket=[{**general, 'amount': '4306.04'}])
    terms = commercial.normalize_stedi_271(payload, '98', True, procedure_code='99213',
        service_date=DAY, place_of_service='11', provider_npi=NPI, provider_specialties=['Neurology'])
    assert terms.get('deductible_applies') is None
    assert terms['deductible_remaining_cents'] == 200000
    assert terms['deductible_applicability'] == 'UNKNOWN'
    assert terms['copay_cents'] == 6000
    assert 'Confirm whether the deductible applies to this service.' in terms['review_reasons']


@pytest.mark.parametrize('invalid', [
    {'active': False}, {'coverage_dates_invalid': True}, {'coverage_status_conflict': True},
    {'network_conflict': True}, {'copay_period': 'CALENDAR_YEAR'}, {'copay_cents': None},
    {'coinsurance_percent': None}, {'unresolved_limit_ids': ['limit']}, {'diagnosis_unverified_ids': ['diagnosis']},
    {'qmb_status': 'protected'}, {'has_secondary': True}, {'source_errors': ['error']},
    {'review_reasons': ["The payer's structured and raw responses conflict for applicable cost sharing."]},
    {'review_reasons': ['Confirm which conditional benefit applies to the selected service.']},
    {'review_reasons': ['Confirm whether authorization applies to this service and, if required, that it is approved.']},
])
def test_no_outcome_proof_on_unsafe_financial_evidence(invalid):
    from app.insurance import prebooking_invariants

    terms = {'active': True, 'coverage_level': 'individual', 'network_status': 'in_network',
             'copay_cents': 3000, 'coinsurance_percent': '0', 'copay_period': 'VISIT',
             'copay_id': 'benefit1', 'coinsurance_id': 'benefit2', 'deductible_applies': False,
             'oop_remaining_cents': 100000, **invalid}
    line = {'code': '99213', 'units': 1, 'unit_allowed_cents': 10000,
            'allowed_basis': 'clinic_contract', 'rate_id': 'verified'}
    assert prebooking_invariants.collection_outcomes(terms, line, {'cost_share': 'payer_returned'}) is None


def test_invariant_total_can_leave_component_allocation_unresolved():
    from app.insurance import prebooking_invariants

    terms = {'active': True, 'coverage_level': 'individual', 'network_status': 'in_network',
             'copay_cents': 0, 'coinsurance_percent': '100', 'copay_period': 'VISIT',
             'copay_id': 'benefit1', 'coinsurance_id': 'benefit2', 'oop_remaining_cents': 50000}
    line = {'code': '99213', 'units': 1, 'unit_allowed_cents': 10000,
            'allowed_basis': 'clinic_contract', 'rate_id': 'verified'}
    outcome = prebooking_invariants.collection_outcomes(terms, line, {'cost_share': 'payer_returned'})
    assert outcome['minimum_cents'] == outcome['maximum_cents'] == 10000
    assert outcome['invariant'] and not outcome['components_invariant']
    assert outcome['bounded_missing_balances'] == ['deductible']
    assert prebooking_invariants.collection_outcomes({**terms, 'oop_remaining_cents': None}, line,
        {'cost_share': 'payer_returned'})['minimum_cents'] == 0
    line = {**line, 'allowed_cents': 10000, 'rate_resolution': {'status': 'RESOLVED'},
            'benefits': terms, 'arrival_cost_share_range': outcome,
            'issues': ['Confirm the remaining individual deductible that applies to this visit.']}
    price = {'mode': 'services', 'lines': [line]}
    decision = prebooking_invariants.invariant_single_service(price)
    assert decision['amount_cents'] == 10000
    assert not decision['components_invariant']
    assert prebooking_invariants.invariant_single_service({**price, 'lines': [line, line]}) is None
    assert prebooking_invariants.invariant_single_service({**price, 'conditional': True}) is None
    assert prebooking_invariants.invariant_single_service({**price, 'lines': [{**line, 'allowed_basis': 'bcbstx_rate_fallback'}]}) is None
    assert prebooking_invariants.invariant_single_service({**price, 'lines': [{**line, 'issues': ['Unverified service']}]}) is None


def test_financial_judgment_keeps_repeated_cpt_line_evidence_distinct():
    result = {'_pricing_scope': {'priced_rows': {
        'first': {'id': 'first', 'code': '99213', 'units': 1, 'benefits': {'copay_id': 'first-copay'},
                  'arrival_cost_share_range': {'minimum_cents': 6000}},
        'second': {'id': 'second', 'code': '99213', 'units': 1, 'benefits': {'copay_id': 'second-copay'}}}},
        'lines': [{'code': '99213', 'units': 1}, {'code': '99213', 'units': 1}]}
    first, second = prebooking_evidence.pricing_facts(result)
    assert first['terms']['copay_id'] == 'first-copay'
    assert first['arrival_cost_share_range']['minimum_cents'] == 6000
    assert second['terms']['copay_id'] == 'second-copay'


def _office_scope_evidence(copays=(25, 40)):
    def row(stc, **fields):
        return {'service': {'system': 'STC', 'value': stc}, 'coverageLevel': 'INDIVIDUAL',
                'network': {'indicator': 'IN_NETWORK'}, **fields}

    categories = ('BY', '96')
    payload = {'plans': [{'name': 'Example PPO', 'benefits': {
        'statuses': [row('30', status='ACTIVE_COVERAGE')],
        'coPayment': [row(stc, amount=str(amount), timePeriod='VISIT',
                          **({'messages': ['SPECIALIST']} if stc == '96' else {}))
                      for stc, amount in zip(categories, copays)],
        'coInsurance': [row(stc, percent='0', timePeriod='VISIT',
                            **({'messages': ['SPECIALIST']} if stc == '96' else {}))
                        for stc in categories],
        'deductible': [row('30', amount='500', timePeriod='REMAINING'),
                       row('30', amount='998.90', timePeriod='REMAINING', coverageLevel='FAMILY'),
                       *[row(stc, amount='0', timePeriod=period, coverageLevel=level,
                              **({'messages': ['SPECIALIST']} if stc == '96' else {}))
                         for stc in categories for level in ('INDIVIDUAL', 'FAMILY')
                         for period in ('CALENDAR_YEAR', 'REMAINING')]],
        'outOfPocket': [row('30', amount=amount, timePeriod=period, coverageLevel=level)
                        for level, amount, period in (
                            ('INDIVIDUAL', '1500', 'CALENDAR_YEAR'), ('INDIVIDUAL', '227.53', 'YEAR_TO_DATE'),
                            ('INDIVIDUAL', '1272.47', 'REMAINING'), ('FAMILY', '3000', 'CALENDAR_YEAR'),
                            ('FAMILY', '622.09', 'YEAR_TO_DATE'), ('FAMILY', '2377.91', 'REMAINING'))],
    }}]}
    rules = {'prospective_accumulators': True, 'place_of_service': '11', 'provider_specialties': ['Neurology'],
             'cost_share': 'payer_returned', 'office_service_types': ['BQ', '98', 'BY', '1']}
    terms = {'active': True, 'network_status': 'in_network'}
    line = {'code': '99203', 'id': 'office', 'units': 1, 'allowed_cents': 10036,
            'allowed_basis': 'payer_fee_schedule', 'rate_id': 'synthetic-office-allowance'}
    return payload, rules, terms, line


@pytest.mark.parametrize('copays,expected', [((25, 40), (2500, 4000)), ((0, 0), (0, 0)), ((0, 40), None)])
def test_office_scope_floor_preserves_distinct_service_alternatives(copays, expected):
    from app.insurance.prebooking_invariants import office_scope_floor

    payload, rules, terms, line = _office_scope_evidence(copays)
    proof = office_scope_floor(terms, line, payload, '2026-12-17', rules)
    if expected is None:
        assert proof is None
    else:
        assert (proof['minimum_cents'], proof['maximum_cents']) == expected
        assert proof['service_categories'] == ['96', 'BY']
        assert 'plans[0].benefits.coPayment[0]' in proof['benefit_evidence_ids']
        assert 'plans[0].benefits.coPayment[1]' in proof['benefit_evidence_ids']
        if expected[1] > 0:
            assert 'plans[0].benefits.outOfPocket[2]' in proof['benefit_evidence_ids']
            assert 'plans[0].benefits.outOfPocket[5]' in proof['benefit_evidence_ids']


@pytest.mark.parametrize('blocker', ['unknown_auth', 'conditional', 'low_family_oop', 'raw_conflict',
                                    'unknown_deductible', 'low_allowed', 'other_plan', 'other_service',
                                    'excluded_service', 'modifier', 'limit'])
def test_office_scope_floor_never_erases_material_conditions(blocker):
    from app.insurance.prebooking_invariants import office_scope_floor

    payload, rules, terms, line = _office_scope_evidence()
    benefits = payload['plans'][0]['benefits']
    if blocker == 'unknown_auth':
        benefits['coPayment'][1]['priorAuthIndicator'] = 'U'
    elif blocker == 'conditional':
        benefits['coPayment'][1]['messages'] = ['SPECIALIST ONLY AFTER FIRST VISIT']
    elif blocker == 'low_family_oop':
        benefits['outOfPocket'][4]['amount'] = '2995'
        benefits['outOfPocket'][5]['amount'] = '5'
    elif blocker == 'raw_conflict':
        payload['_prebooking_raw_conflicts'] = [{'evidence_path': 'x12:EB:1'}]
    elif blocker == 'unknown_deductible':
        del benefits['deductible'][-2:]
    elif blocker == 'low_allowed':
        line['allowed_cents'] = 2000
    elif blocker == 'other_plan':
        payload['plans'].append({'name': 'Other medical plan', 'benefits': {'statuses': [
            {'service': {'system': 'STC', 'value': '30'}, 'status': 'ACTIVE_COVERAGE'}]}})
    elif blocker == 'other_service':
        benefits['coPayment'].append({**benefits['coPayment'][0], 'service': {'system': 'STC', 'value': '98'}, 'amount': '0'})
    elif blocker == 'excluded_service':
        benefits['exclusions'] = [{'service': {'system': 'STC', 'value': 'BY'}, 'messages': ['NOT COVERED']}]
    elif blocker == 'modifier':
        line['modifiers'] = ['25']
    else:
        benefits['limitations'] = [{**benefits['coPayment'][0], 'messages': ['MAXIMUM VISITS']}]
    assert office_scope_floor(terms, line, payload, '2026-12-17', rules) is None


def test_fixed_scope_proof_is_independent_of_missing_contract_allowance():
    from app.insurance.prebooking_invariants import office_scope_floor

    payload, rules, terms, line = _office_scope_evidence()
    line.update(allowed_cents=None, allowed_basis=None)
    assert office_scope_floor(terms, line, payload, '2026-12-17', rules)['minimum_cents'] == 2500


def test_office_scope_family_deductible_met_proves_zero_without_annual_individual_limit():
    """Ordinal 112: shared zero copays, exact zero coinsurance, met household deductible."""
    from app.insurance.prebooking_invariants import office_scope_floor

    payload, rules, terms, line = _office_scope_evidence((0, 0))
    benefits = payload['plans'][0]['benefits']
    for row in benefits['coPayment']:
        row['network']['indicator'] = 'IN_AND_OUT_OF_NETWORK'
    family = {'service': {'system': 'STC', 'value': '30'}, 'coverageLevel': 'FAMILY'}
    benefits['deductible'] = [
        {**family, 'network': {'indicator': 'IN_AND_OUT_OF_NETWORK'}, 'amount': '5000', 'timePeriod': 'CALENDAR_YEAR'},
        {**family, 'network': {'indicator': 'IN_NETWORK'}, 'amount': '5000', 'timePeriod': 'YEAR_TO_DATE'},
        {**family, 'network': {'indicator': 'IN_NETWORK'}, 'amount': '0', 'timePeriod': 'REMAINING'}]
    benefits['outOfPocket'] = [row for row in benefits['outOfPocket'] if row['coverageLevel'] == 'FAMILY']
    proof = office_scope_floor(terms, line, payload, '2026-12-17', rules)
    assert proof['minimum_cents'] == proof['maximum_cents'] == 0
    assert 'plans[0].benefits.deductible[2]' in proof['benefit_evidence_ids']
    benefits['deductible'][1]['amount'] = '4990'
    benefits['deductible'][2]['amount'] = '10'
    assert office_scope_floor(terms, line, payload, '2026-12-17', rules) is None


def test_office_scope_zero_annual_service_deductibles_do_not_require_remaining_values():
    """Ordinal 116: scoped annual zero deductible under both candidate services."""
    from app.insurance.prebooking_invariants import office_scope_floor

    payload, rules, terms, line = _office_scope_evidence((20, 45))
    benefits = payload['plans'][0]['benefits']
    benefits['deductible'] = [row for row in benefits['deductible']
                             if row['service']['value'] == '30' or row['timePeriod'] != 'REMAINING']
    proof = office_scope_floor(terms, line, payload, '2026-12-17', rules)
    assert (proof['minimum_cents'], proof['maximum_cents']) == (2000, 4500)
    assert 'plans[0].benefits.deductible[3]' in proof['benefit_evidence_ids']


@pytest.mark.parametrize('copays,expected,basis', [((25, 40), 2500, 'office_copay'),
    ((0, 0), 0, 'invariant_service_share')])
def test_prospective_collection_uses_proven_service_floor_instead_of_fee_deposit(monkeypatch, copays, expected, basis):
    from app.insurance import network_participation, prebooking_collection
    from app.insurance.prebooking_invariants import office_scope_floor

    payload, rules, terms, line = _office_scope_evidence(copays)
    proof = office_scope_floor(terms, line, payload, '2026-12-17', rules)
    price = {'mode': 'services', 'complete': False, 'lines': [
        {**line, 'benefits': terms, 'arrival_office_scope_floor': proof}]}
    top = {**terms, 'network_source': 'clinic_library_contract'}
    comparison = {'status': 'matched', 'binding': 'synthetic-binding', 'match_version': 2}
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: {})
    monkeypatch.setattr(prebooking_collection.collection_guidance, 'build', lambda *_: {'basis': 'needs_review'})
    monkeypatch.setattr(prebooking_collection.encounter_summary, 'build', lambda *_: {'complete': False})
    selected = [{'code': '99203', 'id': 'office', 'units': 1}]
    collection = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', top, comparison, price, selected, None, False)
    assert collection['amount_cents'] == expected
    assert collection['basis'] == basis
    if expected == 0:
        assert collection['_invariant_share_cents'] == 0
    assert prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', {**top, 'has_secondary': True}, comparison, price, selected, None, False)['amount_cents'] is None


def test_unresolved_applicable_service_limit_blocks_refundable_deposit_but_not_proven_nonbinding_limit():
    from app.insurance import prebooking_collection

    terms = {'unresolved_limit_ids': ['plans[0].benefits.limitations[6]'], 'active': True}
    price = {'lines': [{'benefits': terms}]}
    assert 'unresolved benefit limit' in prebooking_collection.operational_blocker({}, price, {'amount_cents': None})
    terms['oop_nonbinding_floor'] = {'nonbinding_limit_ids': ['plans[0].benefits.limitations[6]']}
    assert prebooking_collection.operational_blocker({}, price, {'amount_cents': None}) is None


@pytest.mark.parametrize('blocker,expected', [(None, True), ('no_active_office', False),
    ('wrong_network', False), ('no_annual_ceiling', False), ('adverse_office', False),
    ('unknown_limit', False), ('other_plan', False), ('explicit_auth', False), ('not_office', False)])
def test_exhausted_individual_oop_with_exact_active_office_category(blocker, expected):
    from app.insurance import prebooking_collection

    payload, _rules, _terms, _line = _office_scope_evidence()
    benefits = payload['plans'][0]['benefits']
    benefits['statuses'].append({'service': {'system': 'STC', 'value': 'BY'},
        'status': 'ACTIVE_COVERAGE', 'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'}})
    benefits['outOfPocket'][1]['amount'] = '1500'
    benefits['outOfPocket'][2]['amount'] = '0'
    ids = [f'plans[0].benefits.outOfPocket[{index}]' for index in range(3)]
    terms = {'active': True, 'network_status': 'in_network', 'resolved_service_type': 'BY',
        'oop_remaining_cents': 0, 'oop_id': ids[2], 'oop_balance_scope': 'individual_limit_met',
        'accumulator_evidence': {'oop': {'in_network': {'individual': {
            'annual_cents': 150000, 'accumulated_cents': 150000, 'remaining_cents': 0, 'conflict': False,
            'annual_source_id': ids[0], 'source_id': ids[2], 'network_scope': 'tier', 'evidence_ids': ids}}}}}
    selected = {'id': 'office', 'code': '99213', 'units': 1}
    if blocker == 'no_active_office':
        benefits['statuses'].pop()
    elif blocker == 'wrong_network':
        benefits['statuses'][-1]['network']['indicator'] = 'OUT_OF_NETWORK'
    elif blocker == 'no_annual_ceiling':
        terms['accumulator_evidence']['oop']['in_network']['individual']['annual_cents'] = None
    elif blocker == 'adverse_office':
        benefits['statuses'].append({**benefits['statuses'][-1], 'status': 'INACTIVE'})
        terms['coverage_status_conflict'] = True
    elif blocker == 'unknown_limit':
        terms['unresolved_limit_ids'] = ['plans[0].benefits.limitations[0]']
    elif blocker == 'other_plan':
        payload['plans'].append({'name': 'Other PPO', 'benefits': {'statuses': [benefits['statuses'].pop()]}})
    elif blocker == 'explicit_auth':
        benefits['statuses'][-1]['priorAuthIndicator'] = 'REQUIRED'
    elif blocker == 'not_office':
        selected['code'] = '95911'
    price = {'lines': [{'id': 'office', 'benefits': terms}]}
    assert prebooking_collection.covered_zero_without_allowance(payload, price, [selected], '2026-12-17', '11') == expected


def test_limit_payer_call_asks_about_base_coverage_and_additional_allowance():
    from app.insurance import prebooking_payer_call

    result = {'payer': 'UnitedHealthcare', 'collection': {'amount_cents': 0, 'decision': 'deferred'},
              'financial_gaps': ['service_coverage'],
              'collection_blocker': 'The payer reports an unresolved benefit limit for the planned service.'}
    call = prebooking_payer_call.guidance(result, {'stediId': '87726', 'displayName': 'UnitedHealthcare'},
        [{'code': '99203', 'units': 1}], '2026-12-17', pos='11')
    assert call['phone'] == '1-877-842-3210'
    assert 'base covered service' in call['questions'][1]
    assert 'no extra allowance' in call['questions'][1]
    assert '99203' in call['script'] and 'POS 11' in call['script']


@pytest.mark.parametrize('mode,separate,expected', [(None, False, 0), ('aggregate', False, 185409), (None, True, None)])
def test_exact_office_individual_oop_maximum_does_not_need_general_annual_limit(mode, separate, expected):
    """Ordinal 152: exact office IND ceiling exhausted while family has positive balance."""
    from app.insurance.stedi_benefits import accumulators

    def row(stc, **fields):
        return {'service': {'system': 'STC', 'value': stc}, 'coverageLevel': 'INDIVIDUAL',
                'network': {'indicator': 'IN_NETWORK'}, **fields}

    benefits = {'statuses': [row('30', status='ACTIVE_COVERAGE')],
                'coPayment': [row('98', amount='40', timePeriod='VISIT', messages=['OFFICE VISIT'])],
                'outOfPocket': [
                    row('98', coverageLevel=level, amount=amount, timePeriod=period,
                        placesOfService=[{'code': '11'}],
                        messages=['Diagnostic Medical Procedure - Professional; Office Visit - Professional'])
                    for level, amount, period in (
                        ('INDIVIDUAL', '2500', 'CALENDAR_YEAR'), ('INDIVIDUAL', '0', 'REMAINING'),
                        ('FAMILY', '5000', 'CALENDAR_YEAR'), ('FAMILY', '1854.09', 'REMAINING'))]}
    payer = {'plans': [{'name': 'Example PPO', 'benefits': benefits}]}
    terms = commercial.normalize_stedi_271(payer, '98', True, procedure_code='99214',
        service_date='2026-12-17', place_of_service='11', provider_specialties=['Neurology'])
    terms.update(network_status='in_network', separate_copay_limit=separate)
    rules = {'place_of_service': '11', 'provider_specialties': ['Neurology'], 'office_service_types': ['98']}
    if mode:
        rules['oop_family_rule'] = mode
    accumulators.apply(terms, payer, '98', '99214', '2026-12-17', rules)
    assert terms['oop_remaining_cents'] == expected
    if expected == 0:
        assert terms['oop_balance_scope'] == 'individual_limit_met'
        assert terms['oop_annual_cents'] == 250000
        assert terms['oop_annual_id'] == 'plans[0].benefits.outOfPocket[0]'


@pytest.mark.parametrize('amount', [None, 4000])
def test_potentially_controlling_exhausted_oop_blocks_positive_copay_or_deposit(amount):
    from app.insurance import prebooking_collection

    terms = {'network_status': 'in_network', 'oop_balance_scope': 'family_rule_unverified',
             'accumulator_evidence': {'oop': {'in_network': {
                 'individual': {'remaining_cents': 0}, 'family': {'remaining_cents': 185409}}}}}
    price = {'lines': [{'benefits': terms}]}
    assert prebooking_collection.operational_blocker({}, price, {'amount_cents': amount}) == prebooking_collection.POTENTIAL_OOP_ZERO_BLOCKER
    terms['separate_copay_limit'] = True
    assert prebooking_collection.operational_blocker({}, price, {'amount_cents': amount}) is None


def test_one_exhausted_service_does_not_suppress_independently_calculated_other_service():
    from app.insurance import prebooking_collection

    zero = {'benefits': {'oop_remaining_cents': 0}, 'calculation': {'patient_cents': 0}}
    positive = {'benefits': {'oop_remaining_cents': 10000}, 'calculation': {'patient_cents': 2500}}
    assert prebooking_collection.operational_blocker({}, {'lines': [zero, positive]},
                                                      {'amount_cents': 2500}) is None


@pytest.mark.parametrize('specific_deductible, expected', [(None, None), ('0', False), ('500', True)])
@pytest.mark.parametrize('in_network', [True, False])
def test_combined_network_zero_is_not_a_service_deductible_waiver(specific_deductible, expected, in_network):
    from test_prebooking_financial_agent import payer_response, DAY, NPI

    payload = payer_response('73')
    benefits = payload['plans'][0]['benefits']
    tier = 'IN_NETWORK' if in_network else 'OUT_OF_NETWORK'
    benefits.pop('limitations', None)
    network = {'indicator': tier}
    general = {'coverageLevel': 'INDIVIDUAL', 'service': {'system': 'STC', 'value': '30'}}
    diagnostic = {'coverageLevel': 'INDIVIDUAL', 'service': {'system': 'STC', 'value': '73'},
                  'network': network, 'timePeriod': 'VISIT'}
    benefits.update(coPayment=[{**diagnostic, 'amount': '0'}],
                    coInsurance=[{**diagnostic, 'percent': '0.1'}],
                    outOfPocket=[{**general, 'network': network, 'amount': '1500', 'timePeriod': 'CALENDAR_YEAR'},
                                 {**general, 'network': network, 'amount': '1160.16', 'timePeriod': 'REMAINING'}],
                    deductible=[{**general, 'network': network, 'amount': '500', 'timePeriod': 'CALENDAR_YEAR'},
                                {**general, 'network': network, 'amount': '500', 'timePeriod': 'REMAINING'},
                                {**general, 'network': {'indicator': 'IN_AND_OUT_OF_NETWORK'},
                                 'amount': '0', 'timePeriod': 'CALENDAR_YEAR'}])
    if specific_deductible is not None:
        benefits['deductible'].append({**diagnostic, 'amount': specific_deductible, 'timePeriod': 'CALENDAR_YEAR'})
    terms = commercial.normalize_stedi_271(payload, '73', in_network, procedure_code='95886',
        provider_out_of_network_verified=not in_network, service_date=DAY, place_of_service='11', provider_npi=NPI, provider_specialties=['Neurology'])
    assert terms.get('deductible_applies') is expected
    assert terms['deductible_remaining_cents'] == 50000
    assert terms['deductible_annual_cents'] == 50000
    assert terms['copay_cents'] == 0
    assert terms['coinsurance_percent'] == '10.0'
    if expected is None:
        assert 'Confirm whether the deductible applies to this service.' in terms['review_reasons']
        assert not terms.get('deductible_waiver_ids')
        assert set(terms['deductible_applicability_ids']) == {
            'plans[0].benefits.deductible[0]', 'plans[0].benefits.deductible[2]'}
    if in_network:
        from app.insurance import visit_estimate

        codes = [{'code': '95908', 'units': 1}, {'code': '95886', 'units': 1}]
        rates = [{'code': '95908', 'allowed_cents': 10511}, {'code': '95886', 'allowed_cents': 8628}]
        result = visit_estimate.price_lines(codes, rates, terms,
            {'cost_share': 'payer_returned', 'prospective_accumulators': True})
        if expected is None:
            assert not result['complete']
        else:
            assert result['complete'], result
            assert result['patient_max_cents'] == (19139 if expected else 1914)


def test_same_tier_annual_zero_and_positive_deductible_conflict_remains():
    from test_prebooking_financial_agent import payer_response, DAY, NPI

    payload = payer_response('73')
    benefits = payload['plans'][0]['benefits']
    general = {'coverageLevel': 'INDIVIDUAL', 'service': {'system': 'STC', 'value': '30'},
               'network': {'indicator': 'IN_NETWORK'}, 'timePeriod': 'CALENDAR_YEAR'}
    benefits['deductible'] = [{**general, 'amount': '500'}, {**general, 'amount': '0'}]
    terms = commercial.normalize_stedi_271(payload, '30', True, procedure_code=None,
        service_date=DAY, place_of_service='11', provider_npi=NPI, provider_specialties=['Neurology'])
    assert terms.get('deductible_applies') is None
    assert 'Conflicting deductible applicability evidence requires review before calculation.' in terms['review_reasons']
