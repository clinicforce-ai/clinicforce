"""Prospective arrival decisions preserve independent evidence and protections."""
import pytest

from app.insurance import network_participation, prebooking_collection, prebooking_cash
from testing.synthetic_policy import ADVANCE_POLICY, COPAY_POLICY


def diagnostic_case():
    comparison = {'status': 'matched', 'binding': 'synthetic-binding', 'match_version': 2}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'in_network',
                'network_source': 'clinic_library_contract', 'identity': comparison}
    services = [{'id': '95908:0', 'code': '95908', 'units': 1},
                {'id': '95886:1', 'code': '95886', 'units': 2}]
    price = {'complete': False, 'mode': 'services', 'lines': []}
    for service, allowed in zip(services, (10511, 17836)):
        price['lines'].append({**service, 'allowed_cents': allowed, 'allowed_basis': 'clinic_contract',
            'rate_resolution': {'status': 'RESOLVED'},
            'benefits': {'active': True, 'network_status': 'in_network', 'copay_cents': 2000,
                'copay_period': 'DAY', 'copay_id': 'payer-row-1', 'coinsurance_percent': '0',
                'deductible_remaining_cents': None, 'oop_remaining_cents': 10000,
                'reported_options': [{'id': 'payer-row-1', 'kind': 'copay', 'service_type_code': '98',
                    'network': 'IN_NETWORK', 'amount_cents': 2000, 'payer_note': 'DIAGNOSTIC MEDICAL PROCEDURE - PROFESSIONAL'}],
                'requirements': {kind: {'required': 'unknown', 'cleared': False}
                     for kind in ('referral', 'authorization')}}})
    return comparison, benefits, services, price


@pytest.mark.parametrize('payer', ['Example Medical', 'Cigna'])
@pytest.mark.parametrize('policy', [ADVANCE_POLICY, COPAY_POLICY])
def test_prebooking_reuses_independent_diagnostic_copay_with_approved_policy(monkeypatch, payer, policy):
    comparison, benefits, services, price = diagnostic_case()
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: policy)
    answer = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', benefits, comparison, price, services, {'source': 'clinic_library_contract'},
        False, payer_name=payer)
    assert (answer['amount_cents'], answer['basis'], answer['components']) == (2000, 'diagnostic_day_copay', None)
    finalized = prebooking_cash.finalize({'collection': answer, 'coverage': {'status': 'active_today'},
        'financial_gaps': ['deductible']}, network_participation.NMCT_PRACTICE_ID,
        {'stediId': 'EXAMPLE', 'displayName': payer}, '2026-12-18', services)
    assert finalized['collection']['decision'] == 'partial'
    assert finalized['collection']['estimated_patient_responsibility_cents'] is None


@pytest.mark.parametrize('condition', ['policy_missing', 'secondary', 'oop_unverified', 'deductible_applies',
                                       'conflicting_copay', 'nonmatching_diagnostic', 'conditional', 'annual_copay', 'wrong_tier', 'unknown_coinsurance'])
def test_diagnostic_copay_does_not_override_protection_or_unsupported_scope(monkeypatch, condition):
    comparison, benefits, services, price = diagnostic_case()
    monkeypatch.setattr(prebooking_collection, 'configured_policy',
                        lambda *_: {} if condition == 'policy_missing' else ADVANCE_POLICY)
    if condition == 'secondary':
        benefits['has_secondary'] = True
    if condition == 'oop_unverified':
        price['lines'][1]['benefits']['oop_remaining_cents'] = None
    if condition == 'deductible_applies':
        price['lines'][1]['benefits'].update(deductible_applies=True, deductible_remaining_cents=5000)
    if condition == 'conflicting_copay':
        price['lines'][1]['benefits']['copay_cents'] = 3000
    if condition == 'nonmatching_diagnostic':
        price['lines'][1]['benefits']['reported_options'][0]['payer_note'] = 'RADIOLOGY'
    if condition == 'conditional':
        price['lines'][1]['conditions'] = ['CPT-specific approval absent']
    if condition == 'annual_copay':
        price['lines'][1]['benefits']['copay_period'] = 'CALENDAR_YEAR'
    if condition == 'wrong_tier':
        price['lines'][1]['benefits']['reported_options'][0]['network'] = 'OUT_OF_NETWORK'
    if condition == 'unknown_coinsurance':
        price['lines'][1]['benefits']['coinsurance_percent'] = None
    answer = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', benefits, comparison, price, services, {'source': 'clinic_library_contract'},
        False, payer_name='Example Medical')
    assert answer['amount_cents'] is None


@pytest.mark.parametrize('gap,rate_found,source_error', [('deductible', False, False), ('clinic_rate', False, False),
    ('clinic_rate', True, False), ('clinic_rate', False, True)])
def test_bedrock_can_accept_independent_arrival_copay_without_resolving_final_deductible(monkeypatch, gap, rate_found, source_error):
    """The retained BCBS specialist case has a $60 permitted fixed advance."""
    import asyncio
    from unittest.mock import AsyncMock
    from app.api.routers.staff_flow import staff_prebooking_financial_recovery as recovery
    from app.insurance import prebooking_runtime, prebooking_library, prebooking_claim_evidence

    # Deidentified projection of the reconciled current case, including its
    # material-to-liability deductible question and nonbinding OOP amounts.
    result = {'network_status': 'in_network', 'collection': {'amount_cents': 6000, 'basis': 'office_copay'},
              'financial_gaps': [gap], 'patient_min_cents': None, 'patient_max_cents': None,
              '_pricing_scope': {'comparison': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2},
                  'benefits': {'active': True, 'network_status': 'in_network', 'network_source':'clinic_library_contract'}},
              'lines': [{'code': '99213', 'role': 'visit', 'units': 1,
                  'benefits': {'copay_cents': 6000, 'coinsurance_percent': '0', 'oop_remaining_cents': 365000}}]}
    calls = []
    attempted = []
    historical = AsyncMock(return_value={'status': 'historical_claim_identifiers_unavailable'})
    def inspect(*_):
        attempted.append('read_clinical_library')
        if rate_found:
            result.update(financial_gaps=[], patient_min_cents=3000, patient_max_cents=3000)
            result['collection']['amount_cents'] = 3000
        return {'applicable_rates': int(rate_found)}
    def catalog(*_):
        attempted.append('find_library_documents')
        return {'doc_0': {'id': 'synthetic-fee', 'kind': 'fee_schedule'}}
    def search(*args, **kwargs):
        attempted.append('search_library_document')
        if source_error:
            from botocore.exceptions import ClientError
            raise ClientError({'Error': {'Code': 'ServiceUnavailable'},
                               'ResponseMetadata': {'HTTPStatusCode': 503}}, 'GetObject')
        return {'status': 'read', 'searched_scopes': [(args[2], args[3]), *kwargs['additional_scopes']]}
    monkeypatch.setattr(prebooking_library, 'inspect', inspect)
    monkeypatch.setattr(prebooking_library, 'document_catalog', catalog)
    monkeypatch.setattr(prebooking_library, 'search_document', search)
    monkeypatch.setattr(prebooking_claim_evidence, 'read', historical)
    def price(*_):
        return result
    async def select(self, names, facts):
        calls.append(names)
        if len(calls)>1 and gap == 'deductible':
            assert 'accept_supported_arrival' in names
        if 'accept_supported_arrival' in names:
            assert facts['arrival_decision']['amount_cents'] == 6000
            if gap == 'clinic_rate':
                assert names == ['accept_supported_arrival']
                assert 'read_clinical_library' in attempted and 'find_library_documents' in attempted
                assert 'search_library_document' in attempted
                historical.assert_awaited_once()
            else:
                assert 'read_clinical_library' in names or 'targeted_service_inquiry' in names
            self.arguments = {'rule': 'rule_1'}
            return 'accept_supported_arrival', 'accepted-ref'
        chosen = next(name for name in ('inspect_raw_271', 'read_clinical_library', 'find_library_documents',
                                        'search_library_document', 'read_historical_claim_evidence') if name in names)
        return chosen, 'research-ref'

    monkeypatch.setattr(prebooking_runtime.Execution,'select',select)
    monkeypatch.setattr(recovery.prebooking_271,'recover',lambda payload,*_: {**payload, 'raw_reviewed':True})
    paid=AsyncMock()
    monkeypatch.setattr(recovery.prebooking_recovery,'check',paid)

    async def run():
        token=prebooking_runtime.current.set(prebooking_runtime.Execution({}))
        try:
            return await recovery.reprice(price, practice_id='primary', details={},
                context={'place_of_service':'11'}, payer={'stediId':'EXAMPLE','displayName':'Example Medical'},
                provider={'npi':'1234567893'}, payload={'x12':'synthetic'}, service_date='2026-12-18',
                lines=[{'id':'99213:0','code':'99213','units':1}], client=object(), check_ids=[],
                unresolved=set(), provisional=False, uncertain=False)
        finally:
            prebooking_runtime.current.reset(token)
    estimate, _, _ = asyncio.run(run())
    assert estimate['benefit_review']['stop_reason'] == ('benefits_reconciled' if rate_found else 'arrival_amount_supported')
    assert estimate['financial_gaps'] == ([] if rate_found else [gap])
    assert estimate['collection']['amount_cents'] == (3000 if rate_found else 6000)
    assert estimate['patient_min_cents'] == (3000 if rate_found else None)
    assert any('accept_supported_arrival' in menu for menu in calls) is not rate_found
    if source_error:
        assert attempted.count('search_library_document') == 2
    paid.assert_not_awaited()


@pytest.mark.parametrize('restriction,expected', [(None, 7615), ('payer_policy', 0), ('member_estimate_required', 0), ('secondary', 0),
    ('public_program', 0), ('out_of_pocket_exhausted', 0), ('requirements', 0), ('coverage_scope', 0),
    ('different_setting', 0), ('uncertain_submission', 0), ('mismatched_identity', 0), ('multi_service', 0),
    ('verified_zero', 0), ('previous_payment', 6615)])
def test_approved_oon_office_reference_deposit(monkeypatch, restriction, expected):
    """Retained Allied office parameters: OON 0% coins, missing allowance/deductible."""
    from app.insurance import prebooking_reference_pricing
    payer={'stediId':'SYNTHETIC-ALLIED','displayName':'Allied Commercial'}
    selected=[{'id':'99213:0','code':'99213','units':1}]
    terms={'active':True,'network_status':'out_of_network','coinsurance_percent':'0.00',
           'deductible_applies':None,'deductible_remaining_cents':None,'copay_cents':None,
           'accumulator_evidence':{'oop':{'out_of_network':{
               'individual':{'remaining_cents':306421,'evidence_ids':['plans[0].benefits.outOfPocket[17]']},
               'family':{'remaining_cents':624057,'evidence_ids':['plans[0].benefits.outOfPocket[58]']}}}}}
    benefits={'active':True,'network_status':'out_of_network','network_source':'payer_participation_message'}
    review={}
    result={'coverage':{'status':'active_today'},'patient_registration':{'member_id':'SYNTHETIC'},
        'network_status':'out_of_network','network_evidence':{'source':'payer_participation_message'},
        'plan_name':'Example PPO','place_of_service':'11','financial_gaps':['deductible','payer_allowance'],
        'collection':{'amount_cents':None,'basis':'needs_review','reason':'Allowance unavailable.'},
        '_pricing_scope':{'benefits':benefits,'comparison':{'status':'matched','binding':'synthetic','match_version':2},
            'priced_rows':{'99213:0':{'id':'99213:0','code':'99213','units':1,'benefits':terms}},'review':review}}
    policy={}
    if restriction=='payer_policy':policy={'mode':'collect_supported_advance','allow_supported_oon_advance':False}
    if restriction=='member_estimate_required':payer={'stediId':'87726','displayName':'UnitedHealthcare'}
    if restriction=='secondary':benefits['has_secondary']=True
    if restriction=='public_program':result['deposit_protected']=True
    if restriction=='out_of_pocket_exhausted':terms['accumulator_evidence']['oop']['out_of_network']['individual']['remaining_cents']=0
    if restriction=='requirements':result['collection_blocker']='Required authorization.'
    if restriction=='coverage_scope':result['financial_gaps'].append('service_coverage')
    if restriction=='different_setting':result['place_of_service']='22'
    if restriction=='uncertain_submission':result['_financial_recovery']={'uncertain_submission':True}
    if restriction=='mismatched_identity':result['_pricing_scope']['comparison']={'status':'review'}
    if restriction=='multi_service':selected.append({'id':'95886:1','code':'95886','units':1})
    if restriction=='verified_zero':terms.update(copay_cents=0,deductible_applies=False)
    if restriction=='previous_payment':review['payments']={'amount_cents':1000,'reference':'synthetic-receipt'}
    monkeypatch.setattr(prebooking_collection,'configured_policy',lambda *_:policy)
    monkeypatch.setattr(prebooking_reference_pricing,'references',lambda *_: ([{'code':'99213','units':1,
        'amount_cents':7615,'basis':'bcbstx_rate_fallback','source':'library:fixture'}],True))
    answer=prebooking_cash.finalize(result,network_participation.NMCT_PRACTICE_ID,payer,'2026-12-18',selected)
    assert answer['collection']['amount_cents']==expected
    assert answer['collection']['estimated_patient_responsibility_cents'] is None
    if expected:
        assert answer['collection']['decision']=='deposit'
        assert answer['deposit_lines'][0]['basis']=='bcbstx_rate_fallback'
        assert 'refund' in answer['collection']['reason'].lower()


def test_invariant_exact_arrival_amount_uses_existing_policy_without_fabricating_components(monkeypatch):
    from app.insurance import prebooking_invariants
    comparison={'status':'matched','binding':'synthetic','match_version':2}
    terms={'active':True,'coverage_level':'individual','network_status':'in_network',
           'copay_cents':0,'coinsurance_percent':'100','copay_period':'VISIT',
           'copay_id':'benefit1','coinsurance_id':'benefit2','oop_remaining_cents':50000}
    benefits={'active':True,'network_status':'in_network','network_source':'clinic_library_contract'}
    service={'id':'99213:0','code':'99213','units':1}
    line={**service,'unit_allowed_cents':10000,'allowed_cents':10000,'allowed_basis':'clinic_contract',
          'rate_id':'verified','rate_resolution':{'status':'RESOLVED'},'benefits':terms,
          'issues':['Confirm the remaining individual deductible that applies to this visit.']}
    line['arrival_cost_share_range']=prebooking_invariants.collection_outcomes(terms,line,{'cost_share':'payer_returned'})
    assert line['arrival_cost_share_range']['invariant'] and not line['arrival_cost_share_range']['components_invariant']
    price={'mode':'services','lines':[line],'complete':False}
    monkeypatch.setattr(prebooking_collection,'configured_policy',lambda *_:ADVANCE_POLICY)
    result=prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,'EXAMPLE',benefits,
        comparison,price,[service],{'source':'clinic_library_contract'},False,payer_name='Example Medical')
    assert result['amount_cents']==10000
    assert result['basis']=='invariant_service_share'
    assert result['components'] is None
    assert 'calculation' not in line and not price['complete']
    finalized=prebooking_cash.finalize({'coverage':{'status':'active_today'},'collection':result,
        'financial_gaps':['deductible']},network_participation.NMCT_PRACTICE_ID,{'stediId':'EXAMPLE'},'2026-12-18',[service])
    assert finalized['collection']['estimated_patient_responsibility_cents']==10000
    assert '_invariant_share_cents' not in finalized['collection']


@pytest.mark.parametrize('oop,policy,expected_basis', [
    (None, ADVANCE_POLICY, 'refundable_reference_advance'),
    (50000, ADVANCE_POLICY, 'office_copay'),
])
def test_policy_office_advance_with_missing_ordinary_oop_is_refundable(monkeypatch, oop, policy, expected_basis):
    comparison = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    benefits = {'active': True, 'network_status': 'in_network', 'network_source': 'clinic_library_contract'}
    service = {'id': 'office', 'code': '99203', 'units': 1}
    line = {**service, 'allowed_cents': 10117, 'allowed_basis': 'bcbstx_rate_fallback',
            'benefits': {'active': True, 'copay_cents': 6000, 'oop_remaining_cents': oop,
                         'coinsurance_percent': '0', 'deductible_applies': False}}
    price = {'mode': 'services', 'lines': [line], 'complete': False}
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: policy)
    monkeypatch.setattr(prebooking_collection.collection_guidance, 'build', lambda *_: {
        'basis': 'office_copay', 'reason': 'Applicable fixed office amount.'})
    monkeypatch.setattr(prebooking_collection.encounter_summary, 'build', lambda *_: {
        'collect_today_cents': 6000, 'complete': False})
    result = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', benefits, comparison, price, [service], {'source': 'clinic_library_contract'}, False)
    assert result['amount_cents'] == 6000 and result['basis'] == expected_basis
    if oop is None:
        final = prebooking_cash.finalize({'coverage': {'status': 'active_today'}, 'collection': result,
             'financial_gaps': ['out_of_pocket']}, network_participation.NMCT_PRACTICE_ID,
             {'stediId': 'EXAMPLE'}, '2026-12-18', [service])
        assert final['collection']['decision'] == 'deposit'
        assert final['collection']['estimated_patient_responsibility_cents'] is None


def test_office_oop_conflict_floor_is_distinct_from_percentage_advance(monkeypatch):
    """A fixed copay's proven OOP floor must not enter the percentage proof path."""
    comparison = {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}
    benefits = {'active': True, 'network_status': 'in_network', 'network_source': 'clinic_library_contract'}
    service = {'id': 'office', 'code': '99203', 'units': 1}
    reason = 'The payer returned conflicting remaining individual out-of-pocket balances.'
    terms = {'active': True, 'network_status': 'in_network', 'copay_cents': 3000,
             'coinsurance_percent': '0', 'copay_period': 'VISIT', 'oop_remaining_cents': None,
             'oop_balance_scope': 'conflict', 'review_reasons': [reason],
             'oop_nonbinding_floor': {'cents': 500000, 'evidence_ids': ['oop-one', 'oop-two']}}
    line = {**service, 'allowed_cents': 11362, 'allowed_basis': 'payer_fee_schedule',
            'benefits': terms, 'issues': [reason]}
    price = {'mode': 'services', 'lines': [line], 'complete': False}
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: {})

    def guidance(evidence, _review):
        projected = evidence['price_range']['lines'][0]
        assert projected['benefits']['oop_remaining_cents'] == 500000
        assert projected['issues'] == []
        return {'basis': 'humana_specialist_copay_advance', 'reason': 'Sourced fixed office amount.'}

    monkeypatch.setattr(prebooking_collection.collection_guidance, 'build', guidance)
    monkeypatch.setattr(prebooking_collection.encounter_summary, 'build', lambda *_: {
        'collect_today_cents': 3000, 'complete': True})
    result = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', benefits, comparison, price, [service], {'source': 'clinic_library_contract'},
        False, payer_name='Humana')
    assert (result['amount_cents'], result['basis']) == (3000, 'humana_specialist_copay_advance')
    assert '_evidence_advance' not in result
    assert terms['oop_remaining_cents'] is None and terms['review_reasons'] == [reason]


@pytest.mark.parametrize('restriction,expected', [(None, True), ('medical_inactive', False),
    ('conditional_specialty', False), ('virtual_only', False), ('required_authorization', False),
    ('unqualified_financial_scope', False), ('separate_copay_max', False), ('different_plan', False), ('named_tier', True), ('medical_conflict', False), ('other_network_inactive', True)])
def test_active_medical_and_explicit_office_copays_prove_covered_exhausted_individual_cap(restriction, expected):
    """A single covered office CPT cannot exceed an exhausted common medical cap."""
    def row(category, **fields):
        return {'service': {'system': 'STC', 'value': category}, 'coverageLevel': 'INDIVIDUAL',
                'network': {'indicator': 'IN_NETWORK'}, **fields}

    payer_benefits = {
        'statuses': [row('30', status='ACTIVE_COVERAGE', insuranceType='PREFERRED_PROVIDER_ORGANIZATION_PPO')],
        'coPayment': [row('98', amount='40', timePeriod='VISIT', priorAuthIndicator='U', messages=['TIER 1 PROVIDER SPECIALIST']),
                      row('98', amount='50', timePeriod='VISIT', priorAuthIndicator='U', messages=['SPECIALIST'])],
        'outOfPocket': [row('30', amount='3000', timePeriod='CALENDAR_YEAR'), row('30', amount='0', timePeriod='REMAINING')]}
    payload = {'plans': [{'name': 'Synthetic PPO', 'benefits': payer_benefits}]}
    ids = ['plans[0].benefits.outOfPocket[0]', 'plans[0].benefits.outOfPocket[1]']
    terms = {'active': True, 'network_status': 'in_network', 'resolved_service_type': '98',
             'oop_remaining_cents': 0, 'oop_id': ids[1], 'oop_balance_scope': 'individual_limit_met',
             'accumulator_evidence': {'oop': {'in_network': {'individual': {
                 'annual_cents': 300000, 'remaining_cents': 0, 'conflict': False,
                 'annual_source_id': ids[0], 'source_id': ids[1], 'network_scope': 'tier', 'evidence_ids': ids}}}}}
    if restriction == 'named_tier':
        payer_benefits['coPayment'][0]['messages'] = ['ANTHEM DIAMOND PROVIDER SPECIALIST']
    elif restriction == 'medical_inactive':
        payer_benefits['statuses'][0]['status'] = 'INACTIVE'
    elif restriction == 'medical_conflict':
        payer_benefits['statuses'].append(row('30', status='INACTIVE_COVERAGE'))
    elif restriction == 'other_network_inactive':
        payer_benefits['statuses'].append(row('30', status='INACTIVE_COVERAGE', network={'indicator': 'OUT_OF_NETWORK'}))
    elif restriction == 'conditional_specialty':
        payer_benefits['coPayment'][1]['messages'] = ['SPECIALIST ONLY AFTER FIRST VISIT']
    elif restriction == 'virtual_only':
        for copay in payer_benefits['coPayment']:
            copay['messages'] = ['TELEMEDICINE SPECIALIST']
    elif restriction == 'required_authorization':
        payer_benefits['coPayment'][0]['priorAuthIndicator'] = 'REQUIRED'
    elif restriction == 'unqualified_financial_scope':
        for copay in payer_benefits['coPayment']:
            copay.pop('messages')
    elif restriction == 'separate_copay_max':
        terms['separate_copay_limit'] = True
    elif restriction == 'different_plan':
        payload['plans'].append({'name': 'Other medical plan', 'benefits': {'coPayment': payer_benefits.pop('coPayment')}})
    selected = {'id': 'office', 'code': '99203', 'units': 1}
    price = {'lines': [{'id': 'office', 'benefits': terms}]}
    assert prebooking_collection.covered_zero_without_allowance(payload, price, [selected], '2026-12-17', '11') is expected


@pytest.mark.parametrize('proven,expected_basis,decision',[(True,'verified_zero_share','insured'),
    (False,'claim_after_service','deferred')])
def test_zero_arrival_decision_requires_verified_zero_evidence(proven, expected_basis, decision):
    from app.insurance.prebooking_benefit_review import supported_collection
    estimate={'collection':{'amount_cents':0,'basis':'claim_after_service','reason':'Claim processing.'},
              'coverage':{'status':'active_today'},'estimate_status':'priced' if proven else 'needs_review',
              'patient_min_cents':0 if proven else None,'patient_max_cents':0 if proven else None,
              'financial_gaps':[] if proven else ['cost_sharing']}
    assert supported_collection(estimate) is proven
    finalized=prebooking_cash.finalize(estimate,'primary',{'stediId':'EXAMPLE'},'2026-12-18',[])
    assert finalized['collection']['basis']==expected_basis
    assert finalized['collection']['decision']==decision
    assert finalized['collection']['estimated_patient_responsibility_cents']==(0 if proven else None)


@pytest.mark.parametrize('basis', ['office_copay', 'independent_component', 'diagnostic_day_copay', 'covered_oon_share'])
@pytest.mark.parametrize('verified', [False, True])
def test_zero_component_is_not_a_resolved_estimate_without_full_liability(basis, verified):
    from app.insurance.prebooking_benefit_review import supported_collection
    estimate = {'collection': {'amount_cents': 0, 'basis': basis, 'reason': 'No fixed copay.'},
                'coverage': {'status': 'active_today'}, 'estimate_status': 'priced' if verified else 'needs_review',
                'patient_min_cents': 0 if verified else None, 'patient_max_cents': 0 if verified else None,
                'financial_gaps': [] if verified else ['billing_protection', 'deductible']}
    assert supported_collection(estimate) is verified
    result = prebooking_cash.finalize(estimate, 'primary', {'stediId': 'EXAMPLE'}, '2026-12-18', [])
    assert result['collection']['amount_cents'] == 0
    if verified:
        assert result['collection']['basis'] == basis
        assert result['collection']['estimated_patient_responsibility_cents'] == 0
    else:
        assert result['collection']['basis'] == 'clinic_claim_deferral'
        assert result['collection']['decision'] == 'deferred'
        assert result['collection']['estimated_patient_responsibility_cents'] is None
        assert result['financial_gaps'] == ['billing_protection', 'deductible']
        assert result['next_steps']


@pytest.mark.parametrize('condition,expected', [('approved', 2000), ('policy_missing', None),
    ('household_exhausted', None), ('household_missing', None), ('household_binding', None),
    ('unapproved_reference', None), ('required_authorization', None), ('different_source', None)])
def test_diagnostic_reference_advance_uses_nonbinding_common_household_caps(monkeypatch, condition, expected):
    """The same sourced daily copay applies to both diagnostic lines only once."""
    comparison, benefits, services, price = diagnostic_case()
    monkeypatch.setattr(prebooking_collection, 'configured_policy',
                        lambda *_: {} if condition == 'policy_missing' else ADVANCE_POLICY)
    for row in price['lines']:
        row['allowed_basis'] = 'tic_published_reference' if condition == 'unapproved_reference' else 'bcbstx_rate_fallback'
        terms = row['benefits']
        terms.update(oop_remaining_cents=None, oop_balance_scope='family_rule_unverified',
                     accumulator_evidence={'oop': {'in_network': {
                         'individual': {'remaining_cents': 300000, 'conflict': False},
                         'family': {'remaining_cents': 700000, 'conflict': False}}}})
        if condition == 'household_exhausted':
            terms['accumulator_evidence']['oop']['in_network']['family']['remaining_cents'] = 0
        elif condition == 'household_missing':
            terms['accumulator_evidence']['oop']['in_network'].pop('family')
        elif condition == 'household_binding':
            terms['accumulator_evidence']['oop']['in_network']['family']['remaining_cents'] = 1000
        elif condition == 'required_authorization':
            terms['authorization_signal'] = 'required'
    if condition == 'different_source':
        price['lines'][1]['benefits']['copay_id'] = 'another-payer-row'
    answer = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', benefits, comparison, price, services, {'source': 'clinic_library_contract'}, False)
    assert answer['amount_cents'] == expected
    if expected:
        assert answer['basis'] == 'refundable_reference_advance'
        assert all(row['benefits']['oop_remaining_cents'] is None for row in price['lines'])
        final = prebooking_cash.finalize({'collection': answer, 'coverage': {'status': 'active_today'},
            'financial_gaps': ['deductible']}, network_participation.NMCT_PRACTICE_ID,
            {'stediId': 'EXAMPLE'}, '2026-12-18', services)
        assert final['collection']['decision'] == 'deposit'
        assert final['collection']['estimated_patient_responsibility_cents'] is None


@pytest.mark.parametrize('condition,expected', [('approved_general_policy', 2000), ('previous_payment', 1500),
    ('payer_prohibition', 0), ('secondary', 0), ('qmb', 0), ('authorization', 0), ('uncertain_submission', 0)])
def test_clinic_deposit_prefers_sourced_daily_copay_to_full_reference(monkeypatch, condition, expected):
    """The clinic's general deposit approval already permits a bounded advance."""
    from app.insurance import prebooking_reference_pricing
    comparison, benefits, services, price = diagnostic_case()
    for row in price['lines']:
        row['allowed_basis'] = 'bcbstx_rate_fallback'
    policy = {'mode': 'defer_to_claim'} if condition == 'payer_prohibition' else {}
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: policy)
    review = {'payments': {'amount_cents': 500, 'reference': 'synthetic-payment'}} if condition == 'previous_payment' else {}
    answer = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', benefits, comparison, price, services, {'source': 'clinic_library_contract'}, False, review=review)
    result = {'collection': answer, 'coverage': {'status': 'active_today'}, 'place_of_service': '11',
              'network_status': 'in_network', 'network_evidence': {'source': 'clinic_library_contract'},
              'patient_registration': {'member_id': 'SYNTHETIC'}, 'financial_gaps': ['deductible']}
    if condition == 'secondary': result['financial_gaps'].append('secondary_coverage')
    if condition == 'qmb': result['qmb_protected'] = True
    if condition == 'authorization': result['financial_gaps'].append('authorization')
    if condition == 'uncertain_submission': result['_financial_recovery'] = {'uncertain_submission': True}
    monkeypatch.setattr(prebooking_reference_pricing, 'references', lambda *_: (
        [{'code': row['code'], 'units': row['units'], 'amount_cents': row['allowed_cents'],
          'basis': 'bcbstx_rate_fallback', 'source': 'library:fixture'} for row in price['lines']], True))
    final = prebooking_cash.finalize(result, network_participation.NMCT_PRACTICE_ID,
        {'stediId': 'EXAMPLE', 'displayName': 'Example Commercial'}, '2026-12-18', services)
    assert final['collection']['amount_cents'] == expected
    assert final['collection']['estimated_patient_responsibility_cents'] is None
    assert '_evidence_advance' not in final['collection']
    if expected:
        assert final['collection']['basis'] == 'refundable_reference_advance'
        assert final['collection']['decision'] == 'deposit'
        assert len(final['pricing_reference_lines']) == 2
        assert not final.get('deposit_lines')


@pytest.mark.parametrize('code,protected', [('MC', True), ('QM', True), ('HN', True), ('MA', True),
                                             ('MB', True), ('E', True), ('MH', True), ('C1', False), ('PR', False)])
def test_public_program_flags_recognize_x12_medical_insurance_codes(code, protected):
    payload = {'plans': [{'benefits': {'statuses': [{'insuranceTypeCode': code}]}}]}
    assert prebooking_cash.public_program_reported(payload, {'names': ['Example Plan']}) is protected


@pytest.mark.parametrize('route,name,amount', [('87726', 'Example Payer', 0), ('KMQTZ', 'Example Payer', 0),
    ('OTHER-UHC', 'UnitedHealthcare Commercial', 0), ('60054', 'Example Payer', 0),
    ('OTHER-AETNA', 'Aetna Commercial', 0), ('OTHER-COMMERCIAL', 'Example Payer', 10000)])
def test_member_responsibility_estimate_required_before_fee_only_deposit(monkeypatch, route, name, amount):
    from app.insurance import prebooking_reference_pricing
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: {})
    monkeypatch.setattr(prebooking_reference_pricing, 'references', lambda *_: (
        [{'code': '99213', 'units': 1, 'amount_cents': 10000, 'basis': 'bcbstx_rate_fallback',
          'source': 'library:fixture'}], True))
    result = {'collection': {'amount_cents': None}, 'coverage': {'status': 'active_today'},
              'place_of_service': '11', 'network_status': 'in_network', 'plan_name': 'Example PPO',
              'network_evidence': {'source': 'clinic_library_contract'}, 'financial_gaps': ['deductible'],
              'patient_registration': {'member_id': 'SYNTHETIC'}}
    answer = prebooking_cash.finalize(result, network_participation.NMCT_PRACTICE_ID,
        {'stediId': route, 'displayName': name}, '2026-12-18', [{'id': 'office', 'code': '99213', 'units': 1}])
    assert answer['collection']['amount_cents'] == amount
    assert answer['collection']['decision'] == ('deposit' if amount else 'deferred')
    assert answer['collection']['estimated_patient_responsibility_cents'] is None


@pytest.mark.parametrize('restriction, expected', [(None, 2835), ('previous_payment', 1835),
    ('payer_prohibition', 0), ('secondary', 0), ('unbounded_oop', 0)])
def test_conservative_percentage_floor_survives_refundable_policy_gate(monkeypatch, restriction, expected):
    from app.insurance import prebooking_percentage_floor, prebooking_reference_pricing
    comparison, benefits, services, price = diagnostic_case()
    upper = sum(row['allowed_cents'] for row in price['lines'])
    policy = {'mode': 'defer_to_claim'} if restriction == 'payer_prohibition' else {}
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: policy)
    for row in price['lines']:
        row.update(allowed_basis='bcbstx_rate_fallback', rate_id='synthetic-rate',
                   unit_allowed_cents=row['allowed_cents'] // row['units'], rate_source='library:fixture')
        terms = row['benefits']
        terms.update(coverage_level='individual', copay_cents=0, coinsurance_percent='10', coinsurance_id='payer-row-2',
                     oop_remaining_cents=upper + 100, oop_id='payer-row-3')
        if restriction == 'unbounded_oop': terms['oop_remaining_cents'] = None
        row['arrival_percentage_floor'] = prebooking_percentage_floor.percentage_line_floor(
            terms, row, {'cost_share': 'payer_returned', 'prospective_accumulators': True}, upper)
    review = {'payments': {'amount_cents': 1000, 'reference': 'synthetic-payment'}} if restriction == 'previous_payment' else {}
    collection = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        '87726', benefits, comparison, price, services, {'source': 'clinic_library_contract'}, False, review=review)
    result = {'collection': collection, 'coverage': {'status': 'active_today'}, 'place_of_service': '11',
              'network_status': 'in_network', 'network_evidence': {'source': 'clinic_library_contract'},
              'plan_name': 'Example PPO', 'patient_registration': {'member_id': 'SYNTHETIC'},
              'financial_gaps': ['deductible']}
    if restriction == 'secondary': result['financial_gaps'].append('secondary_coverage')
    monkeypatch.setattr(prebooking_reference_pricing, 'references', lambda *_: (
        [{'code': row['code'], 'units': row['units'], 'amount_cents': row['allowed_cents'],
          'basis': 'bcbstx_rate_fallback', 'source': 'library:fixture'} for row in price['lines']], True))
    final = prebooking_cash.finalize(result, network_participation.NMCT_PRACTICE_ID,
        {'stediId': '87726', 'displayName': 'Example Commercial'}, '2026-12-18', services)
    assert final['collection']['amount_cents'] == expected
    assert final['collection']['estimated_patient_responsibility_cents'] is None
    assert final['collection']['decision'] == ('deposit' if expected else 'deferred')
    assert '_evidence_advance' not in final['collection']


@pytest.mark.parametrize('insurance_type,expected', [(None, False), ('PR', False), ('C1', True), ('COMMERCIAL', True), ('MC', False)])
def test_generic_deposit_requires_evidence_of_commercial_family_when_product_unknown(monkeypatch, insurance_type, expected):
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: {})
    result = {'coverage': {'status': 'active_today'}, 'place_of_service': '11', 'network_status': 'in_network',
              'network_evidence': {'source': 'clinic_library_contract'}, 'patient_registration': {'member_id': 'SYNTHETIC'},
              'financial_gaps': ['plan_product', 'cost_sharing']}
    payload = {'benefitsInformation': [{'code': '1', 'serviceTypeCodes': ['30'], 'insuranceTypeCode': insurance_type}]}
    assert prebooking_cash._deposit_permitted(result, network_participation.NMCT_PRACTICE_ID,
        {'stediId': 'EXAMPLE'}, {}, [{'code': '99213'}], payload) is expected


def test_unresolved_variable_copay_contact_identifies_exact_practitioner():
    from app.insurance import prebooking_payer_call
    result = {'collection': {'amount_cents': 0, 'decision': 'deferred'}, 'financial_gaps': ['cost_sharing'],
              'patient_registration': {'member_id': 'SYNTHETIC'}, 'payer': 'UnitedHealthcare'}
    payload = {'benefitsInformation': [{'code': 'B', 'serviceTypeCodes': ['BY'],
        'benefitAmount': '50', 'messages': ['AMOUNT VARIES BY PRACTITIONER']}]}
    guidance = prebooking_payer_call.guidance(result, {'stediId': '87726', 'displayName': 'UnitedHealthcare'},
        [{'code': '99213', 'units': 1}], '2026-12-18', payload, pos='11')
    assert any('rendering practitioner' in question and 'minimum and maximum' in question for question in guidance['questions'])
    assert guidance['phone']


def test_cigna_covered_service_deposit_prohibition_preserves_fee_reference(monkeypatch):
    from app.insurance import prebooking_reference_pricing
    reference = [{'code': '99213', 'units': 1, 'amount_cents': 7615,
                  'basis': 'bcbstx_rate_fallback', 'source': 'library:fixture'}]
    monkeypatch.setattr(prebooking_reference_pricing, 'cigna_no_value_deposit', lambda *_: {
        'amount_cents': 7615, 'deposit_lines': reference})
    result = {'collection': {'amount_cents': None}, 'coverage': {'status': 'active_today'},
              'place_of_service': '10', 'network_status': 'unknown',
              'patient_registration': {'member_id': 'SYNTHETIC'}, 'financial_gaps': ['cost_sharing', 'plan_product']}
    answer = prebooking_cash.finalize(result, network_participation.NMCT_PRACTICE_ID,
        {'stediId': '62308', 'displayName': 'Cigna'}, '2026-12-18', [{'id': 'office', 'code': '99213', 'units': 1}], {'payerId': '62308'})
    assert answer['collection']['amount_cents'] == 0
    assert answer['collection']['decision'] == 'deferred'
    assert answer['collection']['estimated_patient_responsibility_cents'] is None
    assert answer['pricing_reference_lines'] == reference
    assert not answer.get('deposit_lines')
    assert 'prohibits covered-service deposits' in answer['collection']['reason']


@pytest.mark.parametrize('restriction,expected,single', [(restriction, expected, False) for restriction, expected in [
    (None, 4500), ('prior_payment', 3500), ('raw_mirror', 4500), ('raw_conflict', 0),
    ('unbound_second_tier', 0), ('family_only_second_tier', 0), ('selected_raw_mirror', 4500), ('limit_exhausted', 0),
    ('unknown_cap', 0), ('different_tier_copay', 0), ('protected', 0),
    ('office_authorization', 0), ('policy_denies', 0), ('different_office', 0),
    ('network_conflict', 0), ('uncertain', 0), ('matching_card', 4500),
    ('different_card', 0), ('unbound_card', 0), ('matching_card_raw_conflict', 0),
]] + [(restriction, expected, True) for restriction, expected in [
    (None, 4500), ('prior_payment', 3500), ('matching_card', 4500),
    ('different_card', 0), ('matching_card_raw_conflict', 0), ('protected', 0), ('uncertain', 0),
]])
def test_refundable_oon_office_component_keeps_bundle_liability_unknown(monkeypatch, restriction, expected, single):
    from app.api.routers import commercial_estimator  # Initialize the normal route modules.
    from app.insurance import prebooking_reference_pricing

    office = {'id': 'office', 'code': '99214', 'units': 1}
    imaging = {'id': 'imaging', 'code': '70496', 'units': 1}
    options = [{'id': tier, 'kind': 'copay', 'network': tier, 'amount_cents': 4500,
                'time_period': 'VISIT', 'service_type_code': '98',
                'coverage_level': 'INDIVIDUAL', 'payer_note': 'Specialist'}
               for tier in ('IN_NETWORK', 'OUT_OF_NETWORK')]
    caps = {tier: {level: {'remaining_cents': 50000, 'network_scope': 'tier',
                          'evidence_ids': [f'{tier}-{level}-cap']}
                   for level in ('individual', 'family')}
            for tier in ('in_network', 'out_of_network')}
    terms = {'active': True, 'network_status': 'out_of_network',
             'copay_cents': 4500, 'copay_id': 'OUT_OF_NETWORK', 'copay_period': 'VISIT',
             'coinsurance_percent': '0', 'deductible_applicability': 'ALREADY_MET',
             'oop_balance_scope': 'family_rule_unverified', 'reported_options': options,
             'accumulator_evidence': {'oop': caps}}
    benefits = {'active': True, 'service_date_matches': True, 'network_status': 'out_of_network',
                'network_source': 'clinic_no_insurer_contract'}
    review = {}
    projection = {'network_status': 'out_of_network', 'network_evidence': {'source': 'clinic_no_insurer_contract'},
                  'place_of_service': '11', 'plan_name': 'Example Named PPO', 'plan_type': 'PPO',
                  'financial_gaps': ['deductible', 'payer_allowance'],
                  '_pricing_scope': {'benefits': benefits, 'comparison': {'status': 'matched',
                                      'binding': 'fixture', 'match_version': 2},
                                      'priced_rows': {'office': {**office, 'benefits': terms}}, 'review': review}}
    result = {**projection, 'coverage': {'status': 'active_today'},
              'patient_registration': {'member_id': 'SYNTHETIC'},
              'collection': {'amount_cents': None, 'basis': 'needs_review'},
              'financial_gaps': ['payer_allowance', 'service_coverage'],
              'collection_blocker': 'ClinicForce could not establish coverage for every planned service.',
              '_independent_office': projection}
    if single:
        result.pop('_independent_office')
        result['financial_gaps'] = projection['financial_gaps']
        result['collection_blocker'] = None
    policy = {}
    if restriction == 'prior_payment':
        review['payments'] = {'reference': 'same-visit-fixture', 'amount_cents': 1000}
    for row in options:
        row['plan_index'] = 0
    if restriction in {'raw_mirror', 'raw_conflict', 'unbound_second_tier'}:
        raw = {**options[0], 'id': 'raw-mirror', 'plan_index': None, 'time_period': '27',
               'coverage_level': None, 'effective_dates': {'benefit row.service': 'fixture-day'}}
        if restriction == 'raw_conflict':
            raw['amount_cents'] = 9000
        if restriction == 'unbound_second_tier':
            options[0] = raw
        else:
            options.append(raw)
    if restriction == 'family_only_second_tier':
        options[0]['coverage_level'] = 'FAMILY'
    if restriction == 'selected_raw_mirror':
        options.append({**options[1], 'id': 'raw-selected', 'plan_index': None, 'time_period': '27',
                        'effective_dates': {'benefit row.service': 'fixture-day'}})
        terms['copay_id'] = 'raw-selected'
    if restriction in {'limit_exhausted', 'unknown_cap'}:
        caps['in_network']['family']['remaining_cents'] = 0 if restriction == 'limit_exhausted' else None
    if restriction == 'different_tier_copay':
        options[0]['amount_cents'] = 2500
    if restriction == 'protected':
        result['deposit_protected'] = True
    if restriction == 'office_authorization':
        terms['authorization_signal'] = 'required'
    if restriction == 'policy_denies':
        policy = {'mode': 'defer_to_claim'}
    if restriction == 'different_office':
        projection['_pricing_scope'] = {**projection['_pricing_scope'], 'priced_rows': {'another-office': office}}
    if restriction == 'network_conflict':
        benefits['network_conflict'] = True
    if restriction == 'uncertain':
        result['_financial_recovery'] = {'uncertain_submission': True}
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: policy)
    refs = [{**office, 'amount_cents': 11156, 'source': 'fixture office reference'}]
    if not single:
        refs.append({**imaging, 'amount_cents': 22719, 'source': 'fixture procedure reference'})
    monkeypatch.setattr(prebooking_reference_pricing, 'references', lambda *_: (refs, True))

    payer = {'stediId': 'EXAMPLE', 'displayName': 'Example Commercial'}
    payload = {}
    if restriction in {'matching_card', 'different_card', 'unbound_card', 'matching_card_raw_conflict'}:
        from app.insurance import prebooking_plan_identity
        details = {'member_id': 'SYNTHETIC', 'given_name': 'Example', 'family_name': 'Patient', 'birth_date': '1980-01-01'}
        fields = {'member_id': 'SYNTHETIC', 'member_name': 'Example Patient', 'payer': 'Example Commercial',
                  'specialist_copay': '$40.00' if restriction == 'different_card' else '$45.00'}
        if restriction == 'unbound_card':
            fields['member_name'] = 'Different Patient'
        found = prebooking_plan_identity._bound_card({'fields': fields}, details, payer)
        payload, _ = prebooking_plan_identity.reconcile_profile_and_card(payload, found, {})
        assert payload['_prebooking_card_financial_conflict'] is True
        if restriction == 'matching_card_raw_conflict':
            payload['_prebooking_raw_conflicts'] = [{'serviceTypeCodes': ['98']}]
    answer = prebooking_cash.finalize(result, network_participation.NMCT_PRACTICE_ID,
        payer, '2026-12-18', [office] if single else [office, imaging], payload)
    assert answer['collection']['amount_cents'] == expected
    assert answer['collection']['estimated_patient_responsibility_cents'] is None
    assert '_independent_office' not in answer
    if expected:
        assert answer['collection']['basis'] == 'refundable_reference_advance'
        assert answer['collection']['decision'] == 'deposit'
        assert 'office' in answer['collection']['reason']
