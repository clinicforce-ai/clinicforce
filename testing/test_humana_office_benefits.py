"""Humana's shared STC 98 response must select the in-person specialist tier."""
from app.insurance import collection_guidance, commercial
from app.insurance.stedi_benefits.fields import plan_details


def test_one_medical_plan_with_pharmacy_rows_keeps_its_office_oop_balance():
    def row(code, service, **values):
        return {'code': code, 'serviceTypeCodes': [service], **values}

    payload = {'payerId': 'UYORK', 'plans': [{'name': 'Synthetic Medicare PPO'}],
        'benefitsInformation': [
            row('1', '30', planCoverage='Synthetic Medicare PPO', status='ACTIVE_COVERAGE'),
            row('1', '88', status='ACTIVE_COVERAGE'),
            row('C', '88', benefitAmount='0', coverageLevel='INDIVIDUAL',
                inPlanNetworkIndicatorCode='Y'),
            row('G', '30', benefitAmount='6800', timeQualifierCode='23',
                coverageLevel='INDIVIDUAL', inPlanNetworkIndicatorCode='Y'),
            row('G', '30', benefitAmount='6620', timeQualifierCode='29',
                coverageLevel='INDIVIDUAL', inPlanNetworkIndicatorCode='Y'),
            row('1', '98', status='ACTIVE_COVERAGE'),
            row('B', '98', benefitAmount='30', timeQualifierCode='27',
                coverageLevel='INDIVIDUAL', inPlanNetworkIndicatorCode='Y',
                messages=['PHYSICIAN OFFICE VISIT SPECIALIST']),
            row('A', '98', benefitPercent='0', coverageLevel='INDIVIDUAL',
                inPlanNetworkIndicatorCode='Y',
                messages=['PHYSICIAN OFFICE VISIT SPECIALIST'])]}
    benefits = commercial.normalize_stedi_271(payload, '98', True, office_visit=True,
        place_of_service='11', provider_specialties=['Neurology'], service_date='2026-12-15')
    assert benefits['copay_cents'] == 3000
    assert benefits['oop_annual_cents'] == 680000
    assert benefits['oop_remaining_cents'] == 662000
    assert benefits['deductible_remaining_cents'] is None
    assert benefits['oop_quarantined_ids'] == []
    assert benefits['has_secondary'] is False


def test_medical_hmo_type_is_bound_to_active_stc30_plan():
    status = {'service': {'system': 'STC', 'value': '30'},
              'status': 'ACTIVE_COVERAGE',
              'insuranceType': 'HEALTH_MAINTENANCE_ORGANIZATION_HMO_MEDICARE_RISK'}
    response = {'plans': [{'name': 'Synthetic Total Plan',
                           'benefits': {'statuses': [status]}}]}
    assert plan_details(response)['medicare_hmo_evidence'] == 'plans[0].benefits.statuses[0]'
    response['plans'][0]['benefits']['statuses'][0]['status'] = 'INACTIVE'
    assert plan_details(response)['medicare_hmo_evidence'] is None


def test_humana_specialist_office_terms_exclude_other_services_and_combined_tier():
    def row(service, **values):
        return {'service': {'system': 'STC', 'value': service}, **values}

    def office(label, **values):
        return row('98', network={'indicator': 'IN_NETWORK'},
                   coverageLevel='INDIVIDUAL', messages=[label], **values)

    plan = {'name': 'Humana Honor', 'benefits': {
        'statuses': [row('30', status='ACTIVE_COVERAGE', messages=['Medicare PPO']),
                     row('98', status='ACTIVE_COVERAGE')],
        'coPayment': [office('PHYSICIAN OFFICE VISIT PCP', amount=0, timePeriod='CALENDAR_YEAR'),
                      office('PHYSICIAN OFFICE VISIT SPECIALIST', amount=40, timePeriod='VISIT'),
                      office('PHYSICIAN OFFICE VISIT FREESTANDING RAD CTR', amount=0),
                      office('PHYSICIAN OFFICE VISIT COMP OUTPT REHAB FACILITY', amount=0),
                      office('TELEHEALTH VISIT SPECIALIST', amount=40,
                             placesOfService=[{'code': '10'}])],
        'coInsurance': [office('PHYSICIAN OFFICE VISIT PCP', percent=0),
                        office('PHYSICIAN OFFICE VISIT SPECIALIST', percent=0),
                        office('PHYSICIAN OFFICE VISIT FREESTANDING RAD CTR', percent=0),
                        office('PHYSICIAN OFFICE VISIT COMP OUTPT REHAB FACILITY', percent=0)],
        'outOfPocket': [row('30', amount=7900, timePeriod='CALENDAR_YEAR',
                            coverageLevel='INDIVIDUAL', network={'indicator': 'IN_NETWORK'}),
                        row('30', amount=7522.99, timePeriod='REMAINING',
                            coverageLevel='INDIVIDUAL', network={'indicator': 'IN_AND_OUT_OF_NETWORK'}),
                        row('30', amount=4237.99, timePeriod='REMAINING',
                            coverageLevel='INDIVIDUAL', network={'indicator': 'IN_NETWORK'})],
        'limitations': [office('PHYSICIAN OFFICE VISIT SPECIALIST', percent=1,
                               timePeriod='VISIT'),
                        row('30', amount=9987724.98, timePeriod='REMAINING',
                            coverageLevel='INDIVIDUAL', network={'indicator': 'IN_AND_OUT_OF_NETWORK'})],
        'nonCovered': [office('PHYSICIAN OFFICE DOCTOR ON DEMAND NOT COVERED', amount=0)],
    }}
    payload = {'payerId': 'UYORK', 'plans': [plan]}
    benefits = commercial.normalize_stedi_271(
        payload, '98', True, procedure_code='99203', office_visit=True,
        service_date='2026-11-16', place_of_service='11',
        provider_specialties=['Neurology'], visit_context={'reason': 'memory'})
    assert benefits['active'] is True
    assert benefits['coverage_status_conflict'] is False
    assert benefits['copay_cents'] == 4000
    assert benefits['coinsurance_percent'] == '0'
    assert benefits['copay_period'] == 'VISIT'
    assert benefits['oop_remaining_cents'] == 423799
    assert benefits['oop_annual_cents'] == 790000
    assert benefits['source_errors'] == []
    assert benefits['deductible_applicability'] == 'UNKNOWN'
    assert benefits['plan_details']['medicare_ppo_evidence']
    assert all('both active coverage and inactive' not in reason
               for reason in benefits['review_reasons'])
    identity = {'status': 'matched', 'binding': 'synthetic-binding', 'match_version': 2}
    benefits.update(identity=identity, network_status='in_network',
                    network_source='clinic_library_contract')
    result = {'payer': 'Humana Health Plan', 'plan_details': {'stedi': benefits['plan_details']},
              'identity': identity, 'benefits': benefits,
              'billing_protection': {'status': 'not_qmb', 'identity_binding': identity['binding'],
                                     'reference': 'synthetic-check', 'verified_at': '2026-11-16T12:00:00Z'},
              'nmct_fixed_office_copay_advance_enabled': True,
              'price_range': {'mode': 'services', 'complete': False,
                              'lines': [{'id': 'office', 'code': '99203', 'units': 1,
                                         'allowed_cents': None,
                                         'rate_resolution': {'status': 'RATE_UNAVAILABLE'},
                                         'benefits': benefits,
                                         'issues': [*benefits['review_reasons'],
                                                    'Verify the payer plan category and active database fee for this code, modifier and visit.']}]}}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 4000
    assert guidance['collection_rule']['mode'] == 'nmct_fixed_office_copay_advance'
