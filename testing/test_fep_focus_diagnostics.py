"""FEP Blue Focus neurological-testing pricing with bounded plan evidence."""

from copy import deepcopy

from app.insurance import collection_guidance, commercial, fep_focus_diagnostics, fep_preferred, visit_estimate


DATE = '2026-12-14'
SOURCE_ROWS = [
    {'service': {'system': 'STC', 'value': '73'}, 'network': {'indicator': 'IN_NETWORK'},
     'coverageLevel': 'INDIVIDUAL', 'percent': '0.3',
     'messages': ['Laboratory and radiology diagnostic category']},
    {'service': {'system': 'STC', 'value': '73'}, 'network': {'indicator': 'IN_NETWORK'},
     'coverageLevel': 'INDIVIDUAL', 'percent': '0.3',
     'messages': ['Preferred other diagnostic testing']},
]


def evidence():
    scope = {'service': {'system': 'STC', 'value': '30'},
             'network': {'indicator': 'IN_NETWORK'}, 'coverageLevel': 'INDIVIDUAL'}
    payload = {'subscriber': {'groupNumber': '131'},
               'plans': [{'name': 'FEP BLUE FOCUS',
               'benefits': {'statuses': [{**scope, 'status': 'ACTIVE'}],
                            'coInsurance': deepcopy(SOURCE_ROWS),
                            'deductible': [{**scope, 'amount': '409.83', 'timePeriod': 'REMAINING'},
                                           {**scope, 'amount': '750', 'timePeriod': 'CALENDAR_YEAR'}],
                            'outOfPocket': [{**scope, 'amount': '9341.61', 'timePeriod': 'REMAINING'},
                                            {**scope, 'amount': '10000', 'timePeriod': 'CALENDAR_YEAR'}]}}]}
    benefits = commercial.normalize_stedi_271(payload, '73', True, service_date=DATE)
    benefits.update(active=True, service_date_matches=True, network_status='in_network',
                    network_source='clinic_group_agreement', has_secondary=False,
                    identity={'match_version': 2, 'status': 'matched', 'binding': 'synthetic-binding'})
    return payload, benefits


def test_selected_focus_diagnostics_use_one_deductible_balance_for_a_provisional_advance():
    payload, benefits = evidence()
    codes = [{'id': 'ncs', 'code': '95908', 'units': 1},
             {'id': 'emg', 'code': '95886', 'units': 1}]
    rates = [{'id': 'synthetic-ncs', 'line_id': 'ncs', 'code': '95908',
              'allowed_cents': 10511, 'basis': 'bcbstx_rate_fallback'},
             {'id': 'synthetic-emg', 'line_id': 'emg', 'code': '95886',
              'allowed_cents': 8918, 'basis': 'bcbstx_rate_fallback'}]
    rules = {'cost_share': 'payer_returned', 'place_of_service': '11',
             'fep_preferred_verified': True}
    price = visit_estimate.price_lines(codes, rates, benefits, rules,
                                       payload=payload, service_date=DATE)
    assert price['complete'] is True
    assert [line['calculation']['deductible_cents'] for line in price['lines']] == [10511, 8918]
    assert price['patient_min_cents'] == price['patient_max_cents'] == 19429
    assert all(line['benefits']['coinsurance_percent'] == '30' for line in price['lines'])
    result = {'benefits': benefits, 'identity': benefits['identity'], 'price_range': price,
              'codes': codes, 'selected_ids': ['ncs', 'emg'], 'service_date': DATE,
              'payment_mode': 'insurance', 'payer': 'Blue Cross Blue Shield Tx',
              'collection_policy': {'mode': 'collect_supported_advance', 'approved_by': 'synthetic',
                                    'approved_at': DATE, 'reference': 'synthetic-policy'}}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 19429
    assert guidance['status'] == 'estimated'
    assert 'remaining individual deductible' in guidance['reason']


def test_focus_rule_keeps_unverified_or_conflicting_terms_unresolved():
    payload, benefits = evidence()
    terms = {'review_reasons': ['Confirm which copay or coinsurance term applies, including any visit-count conditions.'],
             'deductible_remaining_cents': 40983, 'oop_remaining_cents': 934161,
             'copay_cents': None}
    rules = {'place_of_service': '11', 'fep_preferred_verified': True}
    for changed_payload, changed_benefits, changed_rules in (
        (payload, benefits, {**rules, 'fep_preferred_verified': False}),
        (payload, {**benefits, 'plan_details': {'names': ['OTHER PLAN'], 'group_number': '131'}}, rules),
        ({'plans': [{**payload['plans'][0], 'benefits': {**payload['plans'][0]['benefits'],
            'coInsurance': [*deepcopy(SOURCE_ROWS), {**SOURCE_ROWS[0], 'percent': '0.2'}]}}]}, benefits, rules),
        ({'plans': [{**payload['plans'][0], 'benefits': {**payload['plans'][0]['benefits'],
            'coPayment': [{'service': {'system': 'CPT', 'value': '95908'},
                           'network': {'indicator': 'IN_NETWORK'}, 'amount': '10'}]}}]}, benefits, rules),
    ):
        candidate = deepcopy(terms)
        assert not fep_focus_diagnostics.apply(candidate, changed_benefits, changed_rules,
                                               changed_payload, DATE, '95908')
        assert candidate == terms


def test_focus_preferred_requires_the_scoped_blue_choice_agreement():
    _, benefits = evidence()
    source = {'billing_provider': {'npi': '1234567890'}, 'location_id': 'synthetic-office'}
    inputs = {'service_date': DATE}
    rules = {'provider_npi': '1234567891', 'place_of_service': '11'}
    agreement = {'decision': 'in_network_contract_supported', 'network_name': 'Blue Choice PPO',
                 'product_network_source': 'clinic_blue_contract_policy',
                 'document_id': 'synthetic-document', 'document_sha256': 'synthetic-checksum',
                 'rendering_npi': '1234567891', 'billing_npi': '1234567890',
                 'location_id': 'synthetic-office', 'place_of_service': '11',
                 'service_date': DATE}
    assert fep_preferred.provider_verified(benefits, source, inputs, rules, agreement)
    assert not fep_preferred.provider_verified(benefits, source, inputs, rules,
                                               {**agreement, 'network_name': 'Other PPO'})
    assert not fep_preferred.provider_verified(benefits, source, inputs, rules,
                                               {**agreement, 'rendering_npi': '0000000000'})
