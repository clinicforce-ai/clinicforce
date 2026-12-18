"""Deidentified benefit-scope regressions from retained prebooking receipts."""
import pytest

from app.insurance import commercial, prebooking_evidence, visit_estimate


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
