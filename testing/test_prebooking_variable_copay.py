"""Exact practitioner copays and range loops from the official UHC EDI guide."""
from copy import deepcopy

import pytest

from app.insurance import commercial, prebooking, prebooking_variable_copay
from test_prebooking_financial_agent import DAY, MEMBER, NPI, PERSON, payer_response


def response():
    payload = payer_response('98')
    payload.update(payerId='87726', payer={'identification': '87726'})
    payload['plans'][0]['name'] = 'Example Commercial'
    payload['plans'][0]['benefits']['statuses'][0]['insuranceType'] = 'COMMERCIAL'
    common = {'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'}, 'timePeriod': 'VISIT',
              'messages': ['OFFICE VISIT', 'AMOUNT VARIES BY PRACTITIONER']}
    payload['plans'][0]['benefits']['coPayment'] = [
        {**common, 'service': {'system': 'STC', 'value': 'BY'}, 'amount': '50'},
        {**common, 'service': {'system': 'STC', 'value': 'BZ'}, 'amount': '30', 'quantity': {'qualifier': 'MINIMUM'}},
        {**common, 'service': {'system': 'STC', 'value': 'BZ'}, 'amount': '60', 'quantity': {'qualifier': 'MAXIMUM'}},
    ]
    payload['x12'] = ('ST*271*0001~HL*1**20*1~NM1*PR*2*EXAMPLE*****PI*87726~'
                      f'HL*2*1*21*1~NM1*1P*1*EXAMPLE*CLINIC****XX*{NPI}~'
                      f'HL*3*2*22*0~NM1*IL*1*EXAMPLE*PAT****MI*{MEMBER}~DMG*D8*19800101~'
                      'EB*1*IND*30*C1~REF*1L*EXAMPLE-GROUP~LS*2120~NM1*PR*2*EXAMPLE PAYER~PER*IC~LE*2120~'
                      'EB*B*IND*BY***27*50*****Y~MSG*OFFICE VISIT~MSG*AMOUNT VARIES BY PRACTITIONER~'
                      'EB*B*IND*BZ***27*30**8H*30**Y~MSG*OFFICE VISIT~MSG*AMOUNT VARIES BY PRACTITIONER~'
                      'EB*B*IND*BZ***27*60**M2*60**Y~MSG*OFFICE VISIT~MSG*AMOUNT VARIES BY PRACTITIONER~'
                      'SE*14*0001~')
    request = prebooking.request_body(PERSON, {'stediId': '87726'}, {'npi': NPI, 'prebooking_pos': '11',
        'person_name': {'firstName': 'Clinic', 'lastName': 'Example'}}, service_type='98', service_date=DAY)
    return payload, request


def test_exact_variable_copay_with_corroborated_range_protocol():
    payload, request = response()
    bound = prebooking_variable_copay.bind_request(payload, request, PERSON, NPI, DAY)
    proof = bound['_prebooking_variable_practitioner_copay']
    assert proof['amount_cents'] == 5000 and len(proof['range_ids']) == 4
    assert proof['commercial_medical']
    assert proof['reference'] == prebooking_variable_copay.REFERENCE
    terms = commercial.normalize_stedi_271(bound, '98', True, procedure_code='99213', place_of_service='11',
        service_date=DAY, provider_npi=NPI, provider_specialties=['Neurology'], visit_context={'prebooking': True})
    assert terms['copay_cents'] == 5000 and terms['resolved_service_type'] == 'BY'
    assert terms['variable_copay_evidence']['row_id'] == 'plans[0].benefits.coPayment[0]'
    assert terms.get('deductible_applies') is not False
    assert terms['coinsurance_percent'] is None


def test_unknown_raw_plan_qualifier_cannot_certify_commercial_collection():
    payload, request = response()
    payload['x12'] = payload['x12'].replace('REF*1L*EXAMPLE-GROUP', 'REF*ZZ*EXAMPLE-GROUP')
    bound = prebooking_variable_copay.bind_request(payload, request, PERSON, NPI, DAY)
    assert not bound['_prebooking_variable_practitioner_copay']['commercial_medical']


@pytest.mark.parametrize('mutate', ['missing_range', 'wrong_provider', 'wrong_date', 'different_raw_amount', 'duplicate_exact', 'missing_person', 'wrong_pos'])
def test_unproved_variable_copay_does_not_create_exact_evidence(mutate):
    payload, request = response()
    if mutate == 'missing_range':
        payload['plans'][0]['benefits']['coPayment'].pop()
    elif mutate == 'wrong_provider':
        request['provider']['npi'] = '1098765432'
    elif mutate == 'wrong_date':
        request['encounter']['dates']['service']['start'] = '2026-12-16'
    elif mutate == 'different_raw_amount':
        payload['x12'] = payload['x12'].replace('BY***27*50', 'BY***27*55')
    elif mutate == 'missing_person':
        request['provider'].pop('name')
    elif mutate == 'wrong_pos':
        request['encounter']['placeOfService']['code'] = '10'
    else:
        payload['plans'][0]['benefits']['coPayment'].append(deepcopy(payload['plans'][0]['benefits']['coPayment'][0]))
    assert '_prebooking_variable_practitioner_copay' not in prebooking_variable_copay.bind_request(payload, request, PERSON, NPI, DAY)


def test_proven_practitioner_office_copay_excludes_different_testing_scope():
    payload, request = response()
    copays = payload['plans'][0]['benefits']['coPayment']
    copays.append({**copays[0], 'amount': '110', 'messages': ['ALLERGY TESTING IN OFFICE VISIT']})
    bound = prebooking_variable_copay.bind_request(payload, request, PERSON, NPI, DAY)
    terms = commercial.normalize_stedi_271(bound, '98', True, procedure_code='99213', place_of_service='11',
        service_date=DAY, provider_npi=NPI, provider_specialties=['Neurology'], visit_context={'prebooking': True})
    assert terms['copay_cents'] == 5000
    assert any(row['id'] == 'plans[0].benefits.coPayment[3]' and row['amount_cents'] == 11000
               for row in terms['reported_options'])


def test_exact_office_scope_excludes_other_procedure_range_but_not_office_conditions():
    payload, request = response()
    copays = payload['plans'][0]['benefits']['coPayment']
    copays.extend([{**copays[0], 'amount': '750', 'quantity': {'qualifier': 'MINIMUM'},
                    'messages': ['MYRINGOPLASTY', 'AMOUNT VARIES BY LOCATION']},
                   {**copays[0], 'amount': '2100', 'quantity': {'qualifier': 'MAXIMUM'},
                    'messages': ['MYRINGOPLASTY', 'AMOUNT VARIES BY LOCATION']}])
    def selected():
        bound = prebooking_variable_copay.bind_request(payload, request, PERSON, NPI, DAY)
        return commercial.normalize_stedi_271(bound, '98', True, procedure_code='99213', place_of_service='11',
            service_date=DAY, provider_npi=NPI, provider_specialties=['Neurology'], visit_context={'prebooking': True})
    assert selected()['copay_cents'] == 5000
    copays[-1]['messages'] = ['OFFICE VISIT', 'AMOUNT VARIES BY LOCATION']
    assert selected()['copay_cents'] is None


def test_independent_variable_office_collection_requires_commercial_and_network_proof():
    from app.insurance.collection.office_copay import office_copay_amount, _nmct_fixed_office_copay

    payload, request = response()
    payload['plans'][0]['benefits']['outOfPocket'] = [{'service': {'system': 'STC', 'value': '30'},
        'coverageLevel': 'INDIVIDUAL', 'network': {'indicator': 'IN_NETWORK'}, 'timePeriod': 'REMAINING', 'amount': '3000'}]
    bound = prebooking_variable_copay.bind_request(payload, request, PERSON, NPI, DAY)
    terms = commercial.normalize_stedi_271(bound, '98', True, procedure_code='99213', place_of_service='11',
        service_date=DAY, provider_npi=NPI, provider_specialties=['Neurology'], visit_context={'prebooking': True})
    terms['network_source'] = 'clinic_library_contract'  # Independently verified contract fixture.
    result = {'prebooking': True, 'payer': 'UnitedHealthcare', 'benefits': terms,
              'identity': {'status': 'matched', 'match_version': 2, 'binding': 'verified-binding'},
              'plan_details': {'stedi': {'names': ['Example Commercial']}}, 'nmct_fixed_office_copay_advance_enabled': True}
    line = {'code': '99213', 'units': 1, 'allowed_cents': 8178, 'allowed_basis': 'payer_fee_schedule',
            'rate_resolution': {'status': 'RESOLVED'}, 'benefits': terms,
            'issues': ['Confirm the remaining individual deductible that applies to this visit.']}
    price = {'mode': 'services', 'lines': [line]}
    guidance = {}
    assert office_copay_amount(result, terms, price, [line], guidance, []) == 5000
    assert guidance['collection_rule']['mode'] == 'nmct_fixed_office_copay_advance'
    # The missing coinsurance and deductible are still unknown.
    assert terms['coinsurance_percent'] is None and terms.get('deductible_applies') is None
    assert not _nmct_fixed_office_copay({**result, 'prebooking': False}, terms, price, [line], 5000)
    assert not _nmct_fixed_office_copay({**result, 'benefits': {**terms, 'has_secondary': True}}, terms, price, [line], 5000)
