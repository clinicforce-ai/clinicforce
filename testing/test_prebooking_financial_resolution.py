"""Arrival arithmetic regressions for otherwise unresolved applicable benefits."""

import pytest

from app.insurance import commercial, prebooking_collection
from app.insurance.stedi_benefits import accumulators
from test_prebooking_financial_agent import DAY, payer_response


@pytest.mark.parametrize("variant,expected", [("ordinary", True), ("aggregate", True), ("embedded", True), ("general", True), ("separate_copay", False),
    ("unknown_maximum", False), ("wrong_network", False), ("uncovered", False),
    ("conditional_limit", False)])
def test_exhausted_family_medical_maximum_proves_covered_office_zero_without_household_rule(variant, expected):
    payload = payer_response("98")
    benefits = payload["plans"][0]["benefits"]
    payload["plans"][0]["name"] = "Example PPO"
    office = {"service": {"system": "STC", "value": "98"}, "network": {"indicator": "IN_NETWORK"},
              "coverageLevel": "FAMILY", "placesOfService": [{"code": "11"}]}
    benefits["statuses"][-1]["network"] = {"indicator": "IN_NETWORK"}
    benefits["outOfPocket"] = [{**office, "amount": "7000", "timePeriod": "CALENDAR_YEAR"},
                               {**office, "amount": "0", "timePeriod": "REMAINING"}]
    if variant == "general":
        for row in benefits["outOfPocket"]:
            row["service"] = {"system": "STC", "value": "30"}
    if variant == "unknown_maximum":
        benefits["outOfPocket"].pop(0)
    if variant == "wrong_network":
        for row in benefits["outOfPocket"]:
            row["network"] = {"indicator": "OUT_OF_NETWORK"}
    if variant == "uncovered":
        benefits["statuses"][-1]["status"] = "NON_COVERED"
    if variant == "conditional_limit":
        benefits["outOfPocket"][-1]["messages"] = ["Applies to specific procedures only"]
    terms = commercial.normalize_stedi_271(payload, "98", True, procedure_code="99214", service_date=DAY,
        place_of_service="11", provider_specialties=["Neurology"])
    terms.update(network_status="in_network", separate_copay_limit=variant == "separate_copay")
    rules = {"place_of_service": "11", "provider_specialties": ["Neurology"], "office_service_types": ["98"]}
    if variant in {"aggregate", "embedded"}:
        rules["oop_family_rule"] = variant
    accumulators.apply(terms, payload, "98", "99214", DAY, rules)
    selected = {"id": "office", "code": "99214", "units": 1}
    price = {"lines": [{"id": "office", "benefits": terms}]}
    assert prebooking_collection.covered_zero_without_allowance(payload, price, [selected], DAY, "11") is expected
    if expected:
        assert terms["oop_remaining_cents"] == 0
        assert terms["oop_balance_scope"] == (variant if variant in {"aggregate", "embedded"} else "family_limit_met")
        assert prebooking_collection.operational_blocker({}, price, {"amount_cents": None}) is None


@pytest.mark.parametrize("variant,expected", [("ordinary", True), ("conditional", False),
    ("other_provider_role", False), ("no_financial_scope", False), ("invalid_percent", False)])
def test_current_ordinary_coinsurance_row_with_exhausted_cap_establishes_office_scope(variant, expected):
    payload = payer_response("30")
    benefits = payload["plans"][0]["benefits"]
    payload["plans"][0]["name"] = "Example PPO"
    scope = {"service": {"system": "STC", "value": "98"}, "network": {"indicator": "IN_NETWORK"},
             "coverageLevel": "INDIVIDUAL"}
    benefits["coInsurance"] = [{**scope, "percent": ".20"}]
    if variant == "conditional":
        benefits["coInsurance"][0]["messages"] = ["Only in some cases"]
    if variant == "other_provider_role":
        benefits["coInsurance"][0]["messages"] = ["Primary Care Physician"]
    if variant == "no_financial_scope":
        benefits.pop("coInsurance")
    if variant == "invalid_percent":
        benefits["coInsurance"][0]["percent"] = "999"
    general = {**scope, "service": {"system": "STC", "value": "30"}}
    benefits["outOfPocket"] = [{**general, "amount": "8000", "timePeriod": "CALENDAR_YEAR"},
                               {**general, "amount": "0", "timePeriod": "REMAINING"}]
    terms = commercial.normalize_stedi_271(payload, "98", True, procedure_code="99214", service_date=DAY,
        place_of_service="11", provider_specialties=["Neurology"])
    terms.update(network_status="in_network")
    rules = {"place_of_service": "11", "provider_specialties": ["Neurology"], "office_service_types": ["98"]}
    accumulators.apply(terms, payload, "98", "99214", DAY, rules)
    selected = {"id": "office", "code": "99214", "units": 1}
    price = {"lines": [{"id": "office", "benefits": terms}]}
    assert prebooking_collection.covered_zero_without_allowance(payload, price, [selected], DAY, "11") is expected


@pytest.mark.parametrize('variant,expected', [('shared', True), ('wrong_tier', False), ('conditional', False)])
def test_explicit_active_office_both_networks_with_confirmed_provider_tier(variant, expected):
    payload = payer_response('98')
    benefits = payload['plans'][0]['benefits']
    payload['plans'][0]['name'] = 'Example PPO'
    status = benefits['statuses'][-1]
    status['network'] = {'indicator': 'IN_AND_OUT_OF_NETWORK' if variant != 'wrong_tier' else 'OUT_OF_NETWORK'}
    if variant == 'conditional':
        status['messages'] = ['Coverage only if services are performed at a facility']
    general = {'service': {'system': 'STC', 'value': '30'}, 'network': {'indicator': 'IN_NETWORK'},
               'coverageLevel': 'INDIVIDUAL'}
    benefits['outOfPocket'] = [{**general, 'amount': '8000', 'timePeriod': 'CALENDAR_YEAR'},
                               {**general, 'amount': '0', 'timePeriod': 'REMAINING'}]
    terms = commercial.normalize_stedi_271(payload, '98', True, procedure_code='99214', service_date=DAY,
        place_of_service='11', provider_specialties=['Neurology'])
    terms.update(network_status='in_network')
    accumulators.apply(terms, payload, '98', '99214', DAY, {'place_of_service': '11'})
    price = {'lines': [{'id': 'office', 'benefits': terms}]}
    assert prebooking_collection.covered_zero_without_allowance(payload, price,
        [{'id': 'office', 'code': '99214', 'units': 1}], DAY, '11') is expected
