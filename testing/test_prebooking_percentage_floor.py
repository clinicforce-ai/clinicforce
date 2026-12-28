"""Validate the conservative advance separately from final insured liability."""
from copy import deepcopy

import pytest

from app.insurance import prebooking_percentage_floor, visit_estimate


def _terms():
    return {'active': True, 'coverage_level': 'individual', 'network_status': 'in_network',
            'deductible_applicability': 'UNKNOWN', 'deductible_applicability_ids': ['shared-zero', 'tier-ded'],
            'copay_cents': 0, 'copay_period': 'VISIT', 'copay_id': 'diagnostic-zero',
            'coinsurance_percent': '10.0', 'coinsurance_id': 'diagnostic-percentage',
            'review_reasons': ['Confirm whether the deductible applies to this service.',
                               'Confirm whether the family or individual out of pocket controls this service.'],
            'requires_review': True, 'authorization_signal': 'not_required', 'referral_signal': 'not_required',
            'oop_balance_scope': 'family_rule_unverified', 'accumulator_evidence': {'oop': {'in_network': {
                'individual': {'remaining_cents': 116016, 'evidence_ids': ['individual-cap']},
                'family': {'remaining_cents': 219540, 'evidence_ids': ['household-cap']}}}}}


def _line(code='95908', amount=10511, units=1, basis='bcbstx_rate_fallback'):
    return {'id': code, 'code': code, 'units': units, 'unit_allowed_cents': amount,
            'allowed_cents': amount * units, 'rate_id': 'approved-rate-' + code,
            'rate_source': 'Approved clinic pricing', 'allowed_basis': basis,
            'rate_resolution': {'status': 'RESOLVED'}, 'conditions': [], 'issues': []}


RULES = {'cost_share': 'payer_returned', 'prospective_accumulators': True}


@pytest.mark.parametrize('first_basis', ['bcbstx_rate_fallback', 'clinic_contract'])
def test_two_line_reference_floor_is_conservative_under_either_deductible_rule(first_basis):
    terms = _terms()
    codes = [{'code': '95908', 'units': 1}, {'code': '95886', 'units': 1}]
    rates = [{'code': '95908', 'allowed_cents': 10511, 'id': 'ncs-rate',
              'basis': first_basis, 'source_reference': 'Approved clinic pricing'},
             {'code': '95886', 'allowed_cents': 8628, 'id': 'emg-rate',
              'basis': 'payer_fee_schedule', 'source_reference': 'Approved payer schedule'}]
    old = deepcopy(terms)
    price = visit_estimate.price_lines(codes, rates, terms, RULES)
    assert not price['complete']
    assert price.get('patient_max_cents') is None
    proof = prebooking_percentage_floor.percentage_reference_floor(price)
    assert proof is not None, price
    assert proof['amount_cents'] == 1914
    assert [row['amount_cents'] for row in proof['line_proofs']] == [1051, 863]
    assert {'shared-zero', 'tier-ded', 'individual-cap', 'household-cap', 'diagnostic-zero',
            'diagnostic-percentage'} <= set(proof['benefit_evidence_ids'])
    assert [row['rate_basis'] for row in proof['line_proofs']] == [first_basis, 'payer_fee_schedule']
    assert terms == old


@pytest.mark.parametrize('bad', [
    {'copay_cents': 100}, {'copay_cents': None}, {'copay_id': None}, {'coinsurance_id': None},
    {'coinsurance_percent': '101'}, {'coinsurance_percent': 'NaN'}, {'has_secondary': True},
    {'coverage_status_conflict': True}, {'diagnosis_unverified_ids': ['diagnosis']},
    {'unresolved_limit_ids': ['limit']}, {'authorization_signal': 'required'},
    {'separate_copay_limit': True}, {'family_oop_zero_applies': True}, {'historical_only': True},
    {'oop_remaining_conflict_ids': ['conflict']}, {'network_status': 'unknown'},
])
def test_percentage_floor_rejects_unresolved_applicable_conditions(bad):
    assert prebooking_percentage_floor.percentage_line_floor({**_terms(), **bad}, _line(), RULES, 19139) is None


@pytest.mark.parametrize('field, value', [
    ('allowed_basis', 'tic_published_reference'), ('allowed_basis', 'payer_out_of_network'),
    ('rate_resolution', {'status': 'RATE_CONFLICT'}), ('rate_source', None),
    ('conditions', ['Not proven applicable']), ('issues', ['Confirm whether this service is covered.']),
])
def test_percentage_floor_rejects_unsupported_price_or_service(field, value):
    assert prebooking_percentage_floor.percentage_line_floor(_terms(), {**_line(), field: value}, RULES, 19139) is None


@pytest.mark.parametrize('family_balance', [0, 10000, None])
def test_whole_visit_cap_prevents_unsafe_sum_of_individual_line_floors(family_balance):
    terms = _terms()
    levels = terms['accumulator_evidence']['oop']['in_network']
    if family_balance is None:
        del levels['family']
    else:
        levels['family']['remaining_cents'] = family_balance
    assert prebooking_percentage_floor.percentage_line_floor(terms, _line(), RULES, 19139) is None


def test_reference_floor_units_and_every_line_must_be_accounted_for():
    line = _line(units=2)
    proof = prebooking_percentage_floor.percentage_line_floor(_terms(), line, RULES, 21022)
    assert proof['amount_cents'] == 2102
    price = {'mode': 'services', 'lines': [{**line, 'arrival_percentage_floor': proof}, _line('95886')]}
    assert prebooking_percentage_floor.percentage_reference_floor(price) is None


def test_reference_floor_retains_unknown_workflow_signals_for_collection_gate():
    terms = _terms()
    terms.update(authorization_signal='unknown', referral_signal='unknown')
    terms['review_reasons'] += [
        'Confirm whether authorization applies to this service and, if required, that it is approved.',
        "Confirm the plan's referral requirement and, if required, that a referral is on file."]
    proof = prebooking_percentage_floor.percentage_line_floor(terms, _line(), RULES, 19139)
    assert proof['amount_cents'] == 1051
    assert proof['authorization_signal'] == proof['referral_signal'] == 'unknown'
    assert terms['requires_review']
    terms['authorization_signal'] = 'required'
    assert prebooking_percentage_floor.percentage_line_floor(terms, _line(), RULES, 19139) is None


@pytest.mark.parametrize('period', [None, '', 'VISIT'])
def test_verified_zero_copay_is_invariant_to_occurrence_period(period):
    terms = {**_terms(), 'copay_period': period}
    proof = prebooking_percentage_floor.percentage_line_floor(terms, _line(amount=10000), RULES, 10000)
    assert proof and proof['amount_cents'] == 1000
    assert prebooking_percentage_floor.percentage_line_floor({**terms, 'copay_cents': 100}, _line(amount=10000), RULES, 10000) is None


def test_single_scope_percentage_floor_supports_modeled_range_without_household_assumption():
    from app.insurance import prebooking_scenarios
    terms = {**_terms(), 'copay_period': None}
    selected = {**_line(code='99214', amount=10000), 'benefits': terms, 'calculation': None}
    floor = prebooking_percentage_floor.percentage_line_floor(terms, selected, RULES, 10000)
    assert floor
    selected['arrival_percentage_floor'] = floor
    price = {'mode': 'services', 'lines': [selected], 'complete': False}
    scenarios = prebooking_scenarios.alternatives(price, RULES)
    assert len(scenarios) == 1 and scenarios[0]['minimum_cents'] == 1000
    assert scenarios[0]['maximum_cents'] == 10000 and scenarios[0]['basis'] == 'reference'


@pytest.mark.parametrize('copay', [None, 0])
def test_percentage_advance_does_not_invent_a_payer_copay(copay):
    terms = {**_terms(), 'copay_cents': copay, 'service_date_matches': True,
             'service_coverage_confirmed': True, 'coinsurance_percent': '20'}
    if copay is None:
        terms.pop('copay_id')
    proof = prebooking_percentage_floor.percentage_line_floor(terms, _line(amount=7615), RULES, 7615)
    assert proof['amount_cents'] == 1523
    assert terms['copay_cents'] == copay
    if copay is None:
        assert 'diagnostic-zero' not in proof['benefit_evidence_ids']
        assert prebooking_percentage_floor.percentage_line_floor(
            {**terms, 'copay_conflict_ids': ['unmatched']}, _line(amount=7615), RULES, 7615) is None


@pytest.mark.parametrize('copay', [None, 0])
def test_office_coinsurance_reaches_arrival_when_full_estimate_is_unavailable(monkeypatch, copay):
    from app.insurance import network_participation, prebooking_cash, prebooking_collection
    match = {"status": "matched", "binding": "synthetic-binding", "match_version": 2}
    benefits = {"active": True, "identity": match, "network_status": "in_network",
                "network_source": "clinic_library_contract", "service_date_matches": True,
                "plan_details": {"names": ["Commercial PPO"]}}
    terms = {**_terms(), "copay_cents": copay, "service_date_matches": True,
             "service_coverage_confirmed": True, "coinsurance_percent": "20"}
    if copay is None:
        terms.pop("copay_id")
    line = _line(code="99204", amount=7615, basis="clinic_contract")
    line.update(benefits=terms, arrival_percentage_floor=prebooking_percentage_floor.percentage_line_floor(
        terms, line, RULES, 7615))
    price = {"mode": "services", "lines": [line], "complete": False}
    services = [{"id": "99204", "code": "99204", "units": 1}]
    practice = network_participation.NMCT_PRACTICE_ID
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: {})
    collection = prebooking_collection._prospective_collection(
        practice, "EXAMPLE", benefits, match, price, services, {}, False,
        place_of_service="11", service_date="2026-12-27")
    assert collection["_evidence_advance"]["amount_cents"] == 1523
    result = {"place_of_service": "11", "coverage": {"status": "active_today"}, "collection": collection,
              "patient_registration": {"matched": True}, "network_status": "in_network",
              "network_evidence": {"source": "clinic_library_contract"}, "patient_given_name": "Test",
              "patient_family_name": "Example", "lines": [line], "financial_gaps": ["cost_sharing"],
              "benefits": benefits}
    monkeypatch.setattr("app.insurance.prebooking_reference_pricing.references",
                        lambda *_: ([{"amount_cents": 7615, "code": "99204", "units": 1}], True))
    final = prebooking_cash.finalize(result, practice, {"displayName": "Example commercial"},
                                     "2026-12-27", services)
    assert final["collection"]["amount_cents"] == 1523
    assert final["collection"]["basis"] == "refundable_reference_advance"
