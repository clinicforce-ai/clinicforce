"""Synthetic office and general-medical responses; no patient records."""
from copy import deepcopy

from app.api.routers import commercial_estimator as api
from app.insurance import commercial, visit_estimate
from app.insurance.stedi_benefits.linked import merge_linked_medical_oop
from app.api.routers.commercial_flow.commercial_previsit_submit import needs_plus_medical_limits


DAY = "2026-11-10"
PERSON = {"memberId": "SYNTHETIC-1", "name": {"person": {"firstName": "Alex", "lastName": "Example"}}}
PLAN = [{"name": "Preferred Provider Organization"}]


def row(code, stc, amount=None, period=None, note=None):
    value = {"code": code, "serviceTypeCodes": [stc], "coverageLevelCode": "IND",
             "inPlanNetworkIndicatorCode": "Y", "planCoverageDescription": PLAN[0]["name"]}
    if amount is not None:
        value["benefitAmount"] = amount
    if period:
        value["timeQualifierCode"] = period
    if note:
        value["messages"] = [note]
    return value


def responses():
    primary = {"payerId": "QDTRP", "subscriber": PERSON, "plans": PLAN,
               "benefitsInformation": [row("1", "98"), row("B", "98", "60", "27", "Specialist"),
                                      row("C", "98", "0", "29"),
                                      {**row("A", "98", note="Specialist"), "benefitPercent": "0"}]}
    general = {"payerId": "QDTRP", "subscriber": PERSON, "plans": PLAN,
               "benefitsInformation": [row("1", "30"), row("C", "30", "1250", "23"),
                                      row("C", "30", "1111.12", "29"),
                                      row("G", "30", "5000", "23"),
                                      row("G", "30", "4290.53", "29")]}
    primary["_service_payloads"] = {"30": general}
    return primary


def test_linked_general_oop_supports_office_copay_without_using_general_deductible():
    payload = responses()
    coverage = {"active_coverages": 1}
    benefits = api._previsit_benefits(payload, coverage, DAY, ["98", "30"],
        inputs={"service_date": DAY, "lines": [{"code": "99203", "units": 1, "service_status": "scheduled"}]}, source={})
    assert benefits["copay_cents"] == 6000
    assert benefits["deductible_remaining_cents"] == 0
    assert benefits["oop_annual_cents"] == 500000
    assert benefits["oop_remaining_cents"] == 429053
    price = visit_estimate.price_lines([{"code": "99203", "units": 1}], [], benefits,
        {"cost_share": "payer_returned"}, payload=payload, service_date=DAY)
    assert price["lines"][0]["benefits"]["deductible_remaining_cents"] == 0
    assert price["lines"][0]["benefits"]["oop_remaining_cents"] == 429053


def test_mismatched_general_response_cannot_supply_office_limit():
    payload = responses()
    payload["_service_payloads"]["30"] = deepcopy(payload["_service_payloads"]["30"])
    payload["_service_payloads"]["30"]["subscriber"] = {**PERSON, "memberId": "SYNTHETIC-OTHER"}
    benefits = api._previsit_benefits(payload, {"active_coverages": 1}, DAY, ["98", "30"],
        inputs={"service_date": DAY, "lines": [{"code": "99203", "units": 1, "service_status": "scheduled"}]}, source={})
    assert benefits["oop_remaining_cents"] is None


def test_conflicting_office_and_general_oop_requires_review():
    office = {"oop_remaining_cents": 10000, "review_reasons": [], "requires_review": False}
    merged = merge_linked_medical_oop(responses(), office, DAY)
    assert merged["oop_remaining_cents"] == 10000
    assert merged["requires_review"] is True
    assert "disagree" in merged["review_reasons"][0]


def test_confirmed_out_of_network_reselects_general_limit():
    payload = responses()
    general = payload["_service_payloads"]["30"]
    general["benefitsInformation"].extend([
        {**row("G", "30", "10000", "23"), "inPlanNetworkIndicatorCode": "N"},
        {**row("G", "30", "9000", "29"), "inPlanNetworkIndicatorCode": "N"},
    ])
    office = api._previsit_benefits(payload, {"active_coverages": 1}, DAY, ["98", "30"],
        inputs={"service_date": DAY, "lines": [{"code": "99203", "units": 1, "service_status": "scheduled"}]}, source={})
    assert office["oop_remaining_cents"] == 429053
    office["network_status"] = "out_of_network"
    merge_linked_medical_oop(payload, office, DAY)
    assert office["oop_annual_cents"] == 1000000
    assert office["oop_remaining_cents"] == 900000
    assert office["deductible_remaining_cents"] == 0


def test_bluecard_home_id_zero_general_deductible_completes_office_limit():
    payload = responses()
    payload['payerId'] = '84980'  # Home-plan echo differs from requested Texas route.
    payload['plans'][0]['name'] = 'PREFERRED PROVIDER OPTION PLUS MEDICAL'
    payload['benefitsInformation'] = [row for row in payload['benefitsInformation']
                                      if not (row.get('code') == 'C' and '98' in row.get('serviceTypeCodes', []))]
    general = payload['_service_payloads']['30']
    general['payerId'] = '84980'
    general['plans'][0]['name'] = 'PREFERRED PROVIDER OPTION PLUS MEDICAL'
    general['benefitsInformation'] = [
        row('1', '30'), row('C', '30', '1000', '23'), row('C', '30', '0', '29'),
        row('G', '30', '5000', '23'), row('G', '30', '4290.53', '29')]
    assert needs_plus_medical_limits(api, {k: v for k, v in payload.items() if k != '_service_payloads'}, DAY)
    benefits = api._previsit_benefits(payload, {'active_coverages': 1}, DAY, ['98', '30'],
        inputs={'service_date': DAY, 'lines': [{'code': '99203', 'units': 1, 'service_status': 'scheduled'}]}, source={})
    assert benefits['copay_cents'] == 6000
    assert benefits['deductible_remaining_cents'] == 0
    assert benefits['deductible_id'].startswith('stc30:')
    assert benefits['oop_remaining_cents'] == 429053
    assert not any('remaining individual deductible' in reason for reason in benefits['review_reasons'])
    priced = commercial.estimate([{'code': '99203', 'units': 1, 'allowed_cents': 11156,
        'rate_id': 'synthetic-clinic-rate'}],
        {**benefits, 'network_status': 'in_network', 'review_reasons': [], 'requires_review': False},
        {'cost_share': 'payer_returned'})
    assert priced['patient_cents'] == 6000
    with_office_deductible = deepcopy(payload)
    with_office_deductible['benefitsInformation'].append(row('C', '98', '0', '29'))
    assert not needs_plus_medical_limits(api, with_office_deductible, DAY)


def test_positive_general_deductible_does_not_establish_office_rule():
    payload = responses()
    payload['benefitsInformation'] = [row for row in payload['benefitsInformation']
                                      if row.get('code') != 'C']
    benefits = api._previsit_benefits(payload, {'active_coverages': 1}, DAY, ['98', '30'],
        inputs={'service_date': DAY, 'lines': [{'code': '99203', 'units': 1, 'service_status': 'scheduled'}]}, source={})
    assert benefits['deductible_remaining_cents'] is None
    assert any('remaining individual deductible' in reason for reason in benefits['review_reasons'])


def test_linked_zero_deductible_is_reselected_for_network_tier():
    payload = responses()
    payload['benefitsInformation'] = [item for item in payload['benefitsInformation']
                                      if item.get('code') != 'C']
    general = payload['_service_payloads']['30']
    general['benefitsInformation'] = [item for item in general['benefitsInformation']
                                      if item.get('code') != 'C'] + [
        row('C', '30', '1000', '23'), row('C', '30', '0', '29'),
        {**row('C', '30', '1000', '23'), 'inPlanNetworkIndicatorCode': 'N'},
        {**row('C', '30', '500', '29'), 'inPlanNetworkIndicatorCode': 'N'}]
    office = api._previsit_benefits(payload, {'active_coverages': 1}, DAY, ['98', '30'],
        inputs={'service_date': DAY, 'lines': [{'code': '99203', 'units': 1, 'service_status': 'scheduled'}]}, source={})
    assert office['deductible_remaining_cents'] == 0
    office['network_status'] = 'out_of_network'
    merge_linked_medical_oop(payload, office, DAY)
    assert office.get('deductible_remaining_cents') is None
    assert any('remaining individual deductible' in reason for reason in office['review_reasons'])
