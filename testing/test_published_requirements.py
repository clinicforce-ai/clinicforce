"""Synthetic product, service and approval boundaries for verified workbook research."""
from copy import deepcopy

import pytest

from app.insurance.contract_requirements import evaluate
from app.insurance import published_plan_benefits
from app.insurance.identity import payer_identity_verified


def test_humana_plan_requires_card_and_payer_match_before_publishing_office_rule():
    payer_plan = {'names': ['Humana Value Choice']}
    card = {'status': 'matched', 'cms_plan_id': 'H7617-057', 'plan_name': 'Humana Value Choice (PPO)'}
    identified = published_plan_benefits.identify_card_plan(payer_plan, card, 'Humana Health Plan', True)
    assert identified['identified_product'] == 'Humana Value Choice PPO H7617-057'
    for wrong in ({**card, 'cms_plan_id': 'H7617-064'}, {**card, 'status': 'unverified'},
                  {**card, 'plan_name': 'Humana Value Choice (HMO)'}):
        assert published_plan_benefits.identify_card_plan(payer_plan, wrong, 'Humana', True) == payer_plan
    assert published_plan_benefits.identify_card_plan(payer_plan, card, 'Humana', False) == payer_plan
    assert published_plan_benefits.identify_card_plan({'names': ['Humana Gold Plus']}, card, 'Humana', True) == {'names': ['Humana Gold Plus']}
    benefits = {'active': True, 'service_date_matches': True, 'deductible_remaining_cents': None}
    published_plan_benefits.apply_plan_terms(benefits, identified, '2026-10-29', True)
    assert benefits['published_preferred_office_copay_cents'] == 3000
    assert benefits['deductible_applies'] is False
    outside = {'active': True, 'service_date_matches': True}
    published_plan_benefits.apply_plan_terms(outside, identified, '2027-01-01', True)
    assert 'published_plan_rule' not in outside
    case_benefits = {**benefits, 'plan_details': identified, 'network_status': 'in_network',
                     'network_source': 'clinic_group_agreement',
                     'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}}
    rules = {'place_of_service': '11', 'provider_office_role': 'specialist'}
    office = published_plan_benefits.apply_office_terms({}, case_benefits, rules, '2026-10-29', '99214')
    assert (office['copay_cents'], office['deductible_applies'], office['coinsurance_percent']) == (3000, False, '0')
    assert published_plan_benefits.apply_office_terms({}, {**case_benefits, 'network_status': 'out_of_network'},
                                                      rules, '2026-10-29', '99214') == {}
    assert published_plan_benefits.apply_office_terms({'copay_cents': 2000}, case_benefits,
                                                      rules, '2026-10-29', '99214')['requires_review'] is True
    assert published_plan_benefits.apply_office_terms({}, case_benefits, rules, '2026-10-29', '99203')['copay_cents'] == 3000


def test_humana_card_member_mismatch_is_reference_only():
    plan = {'names': ['Humana Value Choice']}
    card = {'status': 'conflict', 'conflicts': ['member_id'], 'differences': [],
            'patient_name_matches': True, 'cms_plan_id': 'H7617-057',
            'plan_name': 'Humana Value Choice (PPO)'}
    benefits = {'active': True, 'has_secondary': False}
    reference = published_plan_benefits.conflicting_card_plan_reference(
        plan, card, 'Humana Health Plan', benefits, True, '2026-10-30')
    assert reference == 3000
    assert published_plan_benefits.identify_card_plan(plan, card, 'Humana Health Plan', True) == plan
    for changed in ({'patient_name_matches': False}, {'cms_plan_id': 'H7617-064'},
                    {'conflicts': ['member_id', 'group_number']}, {'differences': ['payer_name']}):
        assert published_plan_benefits.conflicting_card_plan_reference(
            plan, {**card, **changed}, 'Humana Health Plan', benefits, True, '2026-10-30') is None
    assert published_plan_benefits.conflicting_card_plan_reference(
        plan, card, 'Humana Health Plan', benefits, False, '2026-10-30') is None
    pending = {**card, 'status': 'unverified', 'reference_only': True, 'conflicts': []}
    assert published_plan_benefits.conflicting_card_plan_reference(
        plan, pending, 'Humana Health Plan', benefits, True, '2026-10-30') == 3000
    assert published_plan_benefits.identify_card_plan(plan, pending, 'Humana Health Plan', True) == plan
    assert published_plan_benefits.conflicting_card_plan_reference(
        plan, {**pending, 'reference_only': False}, 'Humana Health Plan', benefits, True, '2026-10-30') is None


@pytest.mark.parametrize("change", [None, "no_ppo", "hmo", "other_payer", "conflict", "inactive", "wrong_date", "wrong_pos", "different_code", "payer_referral"])
def test_humana_verified_medicare_ppo_office_referral(change):
    result, context = case("Humana", "HumanaChoice", "99204", day="2026-12-24")
    benefits = result["benefits"]
    plan = benefits["plan_details"] = {"names": ["HumanaChoice"], "medicare_ppo_evidence": "active.30", "response_payer_name": "HUMANA"}
    if change == "no_ppo": plan.pop("medicare_ppo_evidence")
    if change == "hmo": plan["medicare_hmo_evidence"] = "active.hmo"
    if change == "other_payer": context["payer_names"] = ["Other"]
    if change == "conflict": context["plans"].append("HMO")
    if change == "inactive": benefits["active"] = False
    if change == "wrong_date": benefits["service_date_matches"] = False
    if change == "wrong_pos": context["pos"] = "22"
    if change == "different_code": result["codes"][0]["code"] = "95907"
    if change == "payer_referral":
        result["price_range"] = {"lines": [{"id": "0", "code": "99204", "benefits": {
            "requirements": {"referral": {"payer_signal": "required"}}}}]}
    decisions = evaluate(result, context, [])
    if change:
        assert decisions["referral"]["status"] != "Not required"
    else:
        assert decisions["referral"]["status"] == "Not required"
        assert "humana.com" in decisions["referral"]["sources"][0]["url"]
        assert decisions["authorization"]["status"] != "Not required"


def test_humana_exact_ppo_office_visit_has_scoped_referral_and_authorization_rules():
    result, context = case('Humana', 'Humana Value Choice PPO H7617-057', '99214', day='2026-10-29')
    decisions = evaluate(result, context, [])
    assert decisions['referral']['status'] == 'Not required'
    assert decisions['authorization']['status'] == 'Not required'
    new_visit, new_context = case('Humana', 'Humana Value Choice PPO H7617-057', '99203', day='2026-10-30')
    new_decisions = evaluate(new_visit, new_context, [])
    assert new_decisions['referral']['status'] == 'Not required'
    assert new_decisions['authorization']['status'] == 'Not required'
    for other_plan in ['Humana Value Choice', 'Humana Value Choice PPO H7617-064', 'Humana HMO']:
        assert evaluate(result, {**context, 'plans': [other_plan]}, [])['authorization']['status'] != 'Not required'
    assert evaluate(result, {**context, 'pos': '22'}, [])['authorization']['status'] != 'Not required'


def case(payer, product, *codes, pos='11', day='2026-10-14', indication=None):
    result = {'codes': [{'id': str(index), 'code': code, 'units': 1}
                        for index, code in enumerate(codes)], 'benefit_source': 'Stedi',
              'benefits': {'active': True, 'service_date_matches': True,
                           'network_status': 'in_network',
                           'identity': {'status': 'matched', 'binding': 'synthetic', 'match_version': 2}}}
    context = {'service_date': day, 'payer_names': [payer], 'plans': [product],
               'member_id': 'SYNTHETIC', 'group_number': 'SYNTHETIC',
               'rendering_npi': '1111111111', 'billing_npi': '2222222222',
               'pos': pos, 'indication': indication}
    return result, context


def test_aetna_value_plus_99213_office_requires_no_referral_or_prior_authorization():
    result, context = case('Aetna', 'Aetna Medicare Value Plus (PPO)', '99213', day='2026-11-17')
    result['benefits']['plan_details'] = {
        'names': ['Aetna Medicare Value Plus (PPO)'],
        'group_number': '000003-TX', 'plan_number': '000003-TX000083'}
    for kind in ('referral', 'authorization'):
        assert evaluate(result, context, [])[kind]['status'] == 'Not required'
    result['benefits'].update(service_date_matches=False,
                              returned_service_dates={'start': '2026-11-16'})
    for kind in ('referral', 'authorization'):
        assert evaluate(result, context, [])[kind]['status'] == 'Not required'
    for changed in ({'plans': ['Aetna Medicare Signature (PPO)']}, {'pos': '22'},
                    {'service_date': '2026-11-18'}):
        assert evaluate(result, {**context, **changed}, [])['authorization']['status'] != 'Not required'
    other = deepcopy(result)
    other['benefits']['plan_details']['plan_number'] = 'OTHER'
    assert evaluate(other, context, [])['authorization']['status'] != 'Not required'
    for changed in ({'units': 2}, {'modifiers': ['25']}):
        other = deepcopy(result)
        other['codes'][0].update(changed)
        assert evaluate(other, context, [])['authorization']['status'] != 'Not required'
    for code in ('99214', '95908'):
        other, _ = case('Aetna', 'Aetna Medicare Value Plus (PPO)', code, day='2026-11-17')
        other['benefits']['plan_details'] = result['benefits']['plan_details']
        assert evaluate(other, context, [])['authorization']['status'] != 'Not required'


@pytest.mark.parametrize('code', ['99203', '99213'])
def test_aetna_medicare_esa_ppo_office_visit_needs_no_referral(code):
    result, context = case('Aetna', 'Medicare (V01) ESA PPO Plan', code,
                           day='2026-11-19')
    result['benefits'].update(network_status='unknown', service_date_matches=False,
                              returned_service_dates={'start': '2026-11-18'},
                              plan_details={'names': ['Medicare (V01) ESA PPO Plan']})
    context['plans'] = ['CI', 'Aetna Legacy (PPO)', 'Medicare (V01) ESA PPO Plan']
    assert evaluate(result, context, [])['referral']['status'] == 'Not required'
    assert evaluate(result, context, [])['authorization']['status'] != 'Not required'
    for changed in ({'pos': '22'}, {'service_date': '2026-11-20'}):
        assert evaluate(result, {**context, **changed}, [])['referral']['status'] != 'Not required'
    other = deepcopy(result)
    other['benefits']['plan_details']['names'] = ['Aetna Medicare HMO']
    assert evaluate(other, context, [])['referral']['status'] != 'Not required'
    other = deepcopy(result)
    other['benefits']['service_date_matches'] = None
    assert evaluate(other, context, [])['referral']['status'] != 'Not required'


def test_uhc_choice_epo_99203_office_requirements_follow_published_2026_rules():
    result, context = case('UnitedHealthcare', 'CHOICE EPO', '99203', day='2026-11-14')
    decision = evaluate(result, context, [])
    assert decision['referral']['status'] == 'Not required'
    assert decision['authorization']['status'] == 'Not required'
    for changed in ({'plans': ['Select EPO']}, {'pos': '22'}, {'service_date': '2027-01-01'}):
        altered = {**context, **changed}
        assert evaluate(result, altered, [])['authorization']['status'] != 'Not required'
    other, _ = case('UnitedHealthcare', 'CHOICE EPO', '95908', day='2026-11-14')
    assert evaluate(other, context, [])['authorization']['status'] != 'Not required'


def test_uhc_choice_plus_99213_video_needs_no_referral_or_prior_authorization():
    result, context = case('UnitedHealthcare', 'Choice Plus', '99213',
                           pos='10', day='2026-11-14')
    result['benefits'].update(service_date_matches=None, coverage_evidence={
        'status': 'ACTIVE', 'start': '2026-01-01'})
    result['benefits']['identity']['reconciliation_rule'] = 'payer_registration_variant'
    result['benefits']['identity']['status'] = 'warning'
    decisions = evaluate(result, context, [])
    assert decisions['referral']['status'] == 'Not required'
    assert decisions['authorization']['status'] == 'Not required'
    for changed in ({'plans': ['Navigate']}, {'pos': '22'}, {'service_date': '2027-01-01'}):
        assert evaluate(result, {**context, **changed}, [])['authorization']['status'] != 'Not required'


def test_bluecard_ppo_office_referral_and_home_plan_authorization_are_distinct():
    result, context = case('BCBSTX', 'Example PPO ALTNET', '99204', day='2026-11-03')
    result['benefits']['plan_details'] = {'verification_payer': {
        'name': 'Example Blue home plan', 'payer_id': '123'}}
    decisions = evaluate(result, context, [])['procedures'][0]
    assert decisions['referral']['status'] == 'Not required'
    assert decisions['authorization']['status'] == 'Verification required'
    assert 'bluecard-preauth' in decisions['authorization']['sources'][0]['url']
    result['benefits']['plan_details'] = {}
    without_home_plan = evaluate(result, context, [])['procedures'][0]
    assert without_home_plan['referral']['status'] == 'Verification required'
    for product in ('Example HMO ALTNET', 'Example PPOB ALTNET'):
        other = evaluate(result, {**context, 'plans': [product]}, [])['procedures'][0]
        assert other['referral']['status'] == 'Verification required'
    local_ppo = evaluate(result, {**context, 'plans': ['Blue Choice PPO']}, [])['procedures'][0]
    assert local_ppo['referral']['status'] == 'Not required'
    assert local_ppo['referral']['sources'][0]['url'] != decisions['referral']['sources'][0]['url']


@pytest.mark.parametrize('payer,product,code,referral,authorization', [
    ('UnitedHealthcare', 'Choice Plus', '99203', 'Not required', 'Verification required'),
    ('UnitedHealthcare', 'Choice Plus', 'J0585', 'Not required', 'Verification required'),
    ('UnitedHealthcare', 'Choice Plus', '64615', 'Not required', 'Verification required'),
    ('UnitedHealthcare', 'Regional Medicare Advantage PPO', '99203', 'Not required', 'Verification required'),
    ('UnitedHealthcare', 'Regional Medicare Advantage PPO', 'J0585', 'Not required', 'Required'),
    ('UnitedHealthcare', 'Regional Medicare Advantage PPO', '64615', 'Not required', 'Verification required'),
    ('UnitedHealthcare', 'Navigate', '99203', 'Required', 'Verification required'),
    ('UnitedHealthcare', 'Navigate Balanced', '99203', 'Verification required', 'Verification required'),
    ('UnitedHealthcare', 'NexusACO OA', '99203', 'Not required', 'Verification required'),
    ('UnitedHealthcare', 'NexusACO R', '99203', 'Required', 'Verification required'),
    ('UnitedHealthcare', 'NexusACO RB', '99203', 'Verification required', 'Verification required'),
    ('Cigna', 'Cigna PPO', '99203', 'Not required', 'Verification required'),
    ('Cigna', 'Cigna HMO', '99203', 'Required', 'Verification required'),
    ('Cigna', 'Cigna PPO', 'J0585', 'Not required', 'Required'),
    ('Cigna', 'Cigna PPO', '64612', 'Not required', 'Required'),
    ('BCBSTX', 'Blue Choice PPO', '99203', 'Not required', 'Verification required'),
    ('BCBSTX', 'Blue Choice PPO Basic', '99213', 'Not required', 'Verification required'),
    ('BCBSTX', 'BASIC', '99213', 'Verification required', 'Verification required'),
    ('BCBSTX', 'Blue Advantage HMO', '99203', 'Required', 'Verification required'),
    ('BCBSTX', 'Blue Choice PPO', 'J0585', 'Not required', 'Verification required'),
    ('BCBSTX', 'Participating out-of-state BlueCard/BCBS networks', '99203', 'Verification required', 'Verification required'),
    ('Traditional Medicare', 'Original Medicare', '99203', 'Not required', 'Not required'),
    ('Traditional Medicare', 'Original Medicare', '95910', 'Not required', 'Verification required'),
    ('UnitedHealthcare', 'Choice Plus', '95910', 'Not required', 'Verification required'),
])
def test_published_scope_stays_separate_from_member_approval(payer, product, code, referral, authorization):
    result, context = case(payer, product, code)
    decisions = evaluate(result, context, [])
    line = decisions['procedures'][0]
    assert (line['referral']['status'], line['authorization']['status']) == (referral, authorization)
    assert line['referral']['referral_obtained'] == ('NOT APPLICABLE' if referral == 'Not required' else 'UNKNOWN')
    assert line['authorization']['pa_approval'] == ('UNVERIFIED' if authorization != 'Not required' else 'NOT APPLICABLE')
    if authorization == 'Required':
        assert any(source.get('verified_at') for source in line['authorization']['sources'])


def test_original_medicare_opd_pa_does_not_leak_to_physician_office():
    result, context = case('Traditional Medicare', 'Original Medicare', 'J0585', '64615', pos='22')
    opd = evaluate(result, context, [])
    assert [line['authorization']['status'] for line in opd['procedures']] == ['Required', 'Required']
    office = evaluate(result, {**context, 'pos': '11'}, [])
    assert all(line['authorization']['status'] == 'Verification required' for line in office['procedures'])


def test_original_medicare_networkless_office_em_needs_neither_referral_nor_pa():
    result, context = case('Medicare Texas Part B', 'Original Medicare', '99203', pos='11')
    result['benefits']['original_medicare'] = True
    result['benefits']['network_status'] = 'unknown'
    result['benefits']['plan_details'] = {'names': []}
    context['plans'] = []
    decisions = evaluate(result, context, [])
    line = decisions['procedures'][0]
    assert line['referral']['status'] == 'Not required'
    assert line['authorization']['status'] == 'Not required'
    assert line['authorization']['pa_approval'] == 'NOT APPLICABLE'


def test_aetna_open_access_managed_choice_selected_office_and_ncs_rules():
    result, context = case('Aetna', 'Open Access MC', '99203', '95908')
    context['plans'].insert(0, 'CI')
    decisions = evaluate(result, context, [])
    assert [row['referral']['status'] for row in decisions['procedures']] == ['Not required'] * 2
    assert all(row['authorization']['status'] != 'Not required'
               for row in decisions['procedures'])

    # The open-access rule cannot clear a different product or a listed drug.
    assert evaluate(result, {**context, 'plans': ['Managed Choice POS']}, [])['referral']['status'] == 'Verification required'
    botox, botox_context = case('Aetna', 'Open Access MC', '64615')
    assert evaluate(botox, botox_context, [])['authorization']['status'] == 'Verification required'


def test_aetna_signature_diagnostics_keep_preparation_separate_from_approval():
    result, context = case('Aetna', 'Aetna Medicare Signature (PPO)', '95908', '95886',
                           day='2026-10-28')
    result['benefits']['plan_details'] = {
        'names': ['Aetna Medicare Signature (PPO)'],
        'group_number': '000003-TX', 'plan_number': '000003-TX000006'}
    decisions = evaluate(result, context, [])
    assert all(row['referral']['status'] == 'Not required' for row in decisions['procedures'])
    assert all(row['authorization']['status'] == 'Verification required'
               for row in decisions['procedures'])
    assert all(row['authorization']['pa_approval'] == 'UNVERIFIED'
               for row in decisions['procedures'])


def test_same_day_bcbstx_active_271_can_show_network_referral_rule_without_dates():
    result, context = case('BCBSTX', 'Blue Choice PPO', '95908')
    result['benefits']['service_date_matches'] = None
    result['checked_at'] = context['service_date'] + 'T15:00:00Z'
    decisions = evaluate(result, context, [])
    assert decisions['referral']['status'] == 'Not required'
    assert decisions['authorization']['status'] == 'Verification required'
    result['checked_at'] = '2026-10-13T15:00:00Z'
    assert evaluate(result, context, [])['referral']['status'] == 'Not required'


def test_aetna_oxy_ppo_new_office_99204_requirements_are_scoped():
    result, context = case('Aetna', 'Oxy PPO with Rx', '99204', day='2026-10-30')
    context['plans'].insert(0, 'CI')
    decisions = evaluate(result, context, [])
    assert decisions['referral']['status'] == 'Not required'
    assert decisions['authorization']['status'] == 'Not required'
    assert all(row['sources'][0]['source_type'] == 'official_published_rule'
               for row in (decisions['referral'], decisions['authorization']))
    for changed in ({**context, 'plans': ['Other PPO']}, {**context, 'pos': '22'}):
        assert evaluate(result, changed, [])['authorization']['status'] != 'Not required'
    other_code, _ = case('Aetna', 'Oxy PPO with Rx', '95908', day='2026-10-30')
    assert evaluate(other_code, context, [])['authorization']['status'] != 'Not required'
    wrong_date = deepcopy(result)
    wrong_date['benefits']['service_date_matches'] = False
    assert evaluate(wrong_date, context, [])['authorization']['status'] != 'Not required'
    payer_requires_auth = deepcopy(result)
    payer_requires_auth['price_range'] = {'lines': [{'id': '0', 'code': '99204', 'benefits': {
        'requirements': {'authorization': {'payer_signal': 'required'}}}}]}
    assert evaluate(payer_requires_auth, context, [])['authorization']['status'] == 'Required'


def test_bcbstx_in_network_ppo_99213_office_requirements():
    result, context = case('BCBSTX', 'PREFERRED PROVIDER OPTION MEDICAL', '99213')
    context['service_date'] = '2026-10-26'
    decision = evaluate(result, context, [])
    assert decision['referral']['status'] == 'Not required'
    assert decision['procedures'][0]['referral']['status'] == 'Not required'
    assert decision['authorization']['status'] == 'Not required'
    assert decision['procedures'][0]['authorization']['status'] == 'Not required'
    assert decision['authorization']['sources'][0]['source_type'] == 'clinic_confirmation'

    displayed_payer = {**context, 'payer_names': ['Blue Cross Blue Shield Tx']}
    assert evaluate(result, displayed_payer, [])['referral']['status'] == 'Not required'
    assert evaluate(result, displayed_payer, [])['authorization']['status'] == 'Not required'
    assert evaluate(result, {**context, 'plans': ['PREFERRED PROVIDER OPTION MEDICAL', 'Blue Choice PPO']}, [])['authorization']['status'] == 'Not required'
    assert evaluate(result, {**context, 'plans': ['Blue Choice PPO']}, [])['authorization']['status'] == 'Not required'
    assert evaluate(result, {**context, 'plans': ['Health Maintenance Organization Medical']}, [])['referral']['status'] == 'Verification required'
    assert evaluate(result, {**context, 'pos': '22'}, [])['authorization']['status'] == 'Verification required'
    assert evaluate(result, {**context, 'pos': None}, [])['authorization']['status'] == 'Verification required'
    higher, _ = case('BCBSTX', 'PREFERRED PROVIDER OPTION MEDICAL', '99214')
    assert evaluate(higher, context, [])['authorization']['status'] == 'Not required'
    result['price_range'] = {'lines': [{'id': '0', 'code': '99213', 'benefits': {
        'requirements': {'authorization': {'payer_signal': 'required'}}}}]}
    assert evaluate(result, context, [])['authorization']['status'] == 'Required'
    result.pop('price_range')
    result['benefits']['service_date_matches'] = None
    result['checked_at'] = '2026-10-26T15:00:00Z'
    assert evaluate(result, context, [])['authorization']['status'] == 'Not required'
    result['checked_at'] = '2026-10-25T15:00:00Z'
    assert evaluate(result, context, [])['authorization']['status'] == 'Not required'
    result['benefits']['coverage_evidence'] = {'status': 'ACTIVE', 'start': '2026-01-01'}
    assert evaluate(result, context, [])['authorization']['status'] == 'Not required'


@pytest.mark.parametrize('code', ['99202', '99203', '99204', '99205', '99212', '99215'])
def test_bcbstx_ppo_routine_office_code_alone_does_not_need_referral_or_auth(code):
    result, context = case('BCBSTX', 'PREFERRED PROVIDER OPTION MEDICAL', code,
                           day='2026-11-30')
    for kind in ('referral', 'authorization'):
        assert evaluate(result, context, [])[kind]['status'] == 'Not required'
    if code not in {'99213', '99214'}:
        assert evaluate(result, {**context, 'service_date': '2026-11-28'}, [])['authorization']['status'] != 'Not required'
    result['benefits']['active'] = False
    for kind in ('referral', 'authorization'):
        assert evaluate(result, context, [])[kind]['status'] != 'Not required'


def test_bcbstx_plus_99214_office_requirements_follow_patient_bound_saved_visit():
    result, context = case('Blue Cross Blue Shield Tx', 'PREFERRED PROVIDER OPTION PLUS MEDICAL',
                           '99214', day='2026-11-18')
    result['benefits']['service_date_matches'] = None
    result['benefits']['coverage_evidence'] = {'status': 'ACTIVE', 'start': '2026-01-01'}
    decision = evaluate(result, context, [])
    for kind in ('referral', 'authorization'):
        assert decision[kind]['status'] == 'Not required'
        assert decision['procedures'][0][kind]['status'] == 'Not required'
        assert decision[kind]['applicable_scope']['payer_product'] == 'PREFERRED PROVIDER OPTION PLUS MEDICAL'
    assert decision['authorization']['sources'][0]['source_type'] == 'clinic_confirmation'

    surname_warning = deepcopy(result)
    surname_warning['benefits']['identity'].update(
        status='warning', reconciliation_rule=None, can_confirm=True,
        differences=[{'field': 'last_name'}], policy_differences=[], missing_fields=[])
    assert not payer_identity_verified(surname_warning['benefits']['identity'])
    warning_decision = evaluate(surname_warning, context, [])
    assert warning_decision['referral']['status'] == 'Not required'
    assert warning_decision['authorization']['status'] == 'Not required'
    mapped_network = {**context, 'plans': ['CI', context['plans'][0], 'Blue Choice PPO']}
    assert evaluate(surname_warning, mapped_network, [])['authorization']['status'] == 'Not required'
    for changed in ({'can_confirm': False}, {'differences': [{'field': 'first_name'}]},
                    {'policy_differences': [{'field': 'member_id'}]}, {'binding': None}):
        conflicted = deepcopy(surname_warning)
        conflicted['benefits']['identity'].update(changed)
        assert evaluate(conflicted, context, [])['authorization']['status'] != 'Not required'

    wrong_network = deepcopy(result)
    wrong_network['benefits']['network_status'] = 'unknown'
    assert evaluate(wrong_network, context, [])['authorization']['status'] != 'Not required'
    assert evaluate(result, {**context, 'pos': '22'}, [])['authorization']['status'] != 'Not required'
    extra_service = deepcopy(result)
    extra_service['codes'].append({'id': '1', 'code': '95908', 'units': 1})
    assert evaluate(extra_service, context, [])['authorization']['status'] != 'Not required'
    wrong_date = deepcopy(result)
    wrong_date['benefits']['coverage_evidence']['start'] = '2026-11-19'
    assert evaluate(wrong_date, context, [])['authorization']['status'] != 'Not required'
    payer_requires_auth = deepcopy(result)
    payer_requires_auth['benefits']['service_date_matches'] = True
    payer_requires_auth['price_range'] = {'lines': [{'id': '0', 'code': '99214', 'benefits': {
        'requirements': {'authorization': {'payer_signal': 'required'}}}}]}
    assert evaluate(payer_requires_auth, context, [])['authorization']['status'] == 'Required'


def test_uhc_group_lppo_routine_office_followup_requirements():
    result, context = case('UnitedHealthcare',
                           'LPPO-UNITEDHEALTHCARE GROUP MEDICARE ADVANTAGE (PPO)',
                           '99213', day='2026-10-29')
    context['group_number'] = '15725'
    decision = evaluate(result, context, [])
    assert decision['referral']['status'] == 'Not required'
    assert decision['authorization']['status'] == 'Not required'
    assert decision['procedures'][0]['authorization']['status'] == 'Not required'
    for code in ('99202', '99203', '99204', '99212', '99214', '99215'):
        result['codes'] = [{'id': '0', 'code': code, 'units': 1}]
        assert evaluate(result, context, [])['authorization']['status'] == 'Not required'
    result['codes'] = [{'id': '0', 'code': '99213', 'units': 1}]
    assert evaluate(result, {**context, 'plans': ['LPPO-UNITEDHEALTHCARE GROUP MEDICARE ADVANTAGE (PP']}, [])['authorization']['status'] == 'Not required'
    assert evaluate(result, {**context, 'pos': '22'}, [])['authorization']['status'] != 'Not required'
    assert evaluate(result, {**context, 'plans': ['UnitedHealthcare Navigate']}, [])['authorization']['status'] != 'Not required'
    result['benefits']['service_date_matches'] = None
    result['checked_at'] = '2026-10-29T15:00:00Z'
    assert evaluate(result, context, [])['authorization']['status'] == 'Not required'
    result['checked_at'] = '2026-10-28T15:00:00Z'
    assert evaluate(result, context, [])['authorization']['status'] == 'Not required'
    result['benefits']['coverage_evidence'] = {'status': 'ACTIVE', 'start': '2026-01-01'}
    assert evaluate(result, context, [])['authorization']['status'] == 'Not required'


def test_uhc_group_lppo_followup_and_biopsy_keep_separate_requirement_answers():
    result, context = case('UnitedHealthcare',
                           'LPPO-UNITEDHEALTHCARE GROUP MEDICARE ADVANTAGE (PP',
                           '99213', '11104', day='2026-11-09')
    decision = evaluate(result, context, [])
    by_code = {row['code']: row for row in decision['procedures']}
    assert by_code['99213']['referral']['status'] == 'Not required'
    assert by_code['11104']['referral']['status'] == 'Not required'
    assert by_code['99213']['authorization']['status'] == 'Not required'
    assert by_code['11104']['authorization']['status'] == 'Verification required'


def test_uhc_aarp_lppo_routine_new_patient_office_requirements():
    result, context = case('UnitedHealthcare',
                           'LPPO-AARP MEDICARE ADVANTAGE FROM UHC TX-0006 (PPO',
                           '99203', day='2026-11-04')
    office = evaluate(result, context, [])['procedures'][0]
    assert office['referral']['status'] == 'Not required'
    assert office['authorization']['status'] == 'Not required'
    assert evaluate(result, {**context, 'pos': '22'}, [])['authorization']['status'] == 'Verification required'
    assert evaluate(result, {**context, 'plans': ['LPPO-AARP MEDICARE ADVANTAGE FROM UHC TX-0005 (PPO']}, [])['authorization']['status'] == 'Verification required'
    result['benefits']['network_status'] = 'unknown'
    assert evaluate(result, context, [])['referral']['status'] == 'Not required'
    assert evaluate(result, context, [])['authorization']['status'] == 'Verification required'
    result['benefits']['active'] = False
    assert evaluate(result, context, [])['authorization']['status'] == 'Verification required'


def test_99205_transplant_rule_requires_confirmed_indication():
    result, context = case('UnitedHealthcare', 'Choice Plus', '99205')
    ordinary = evaluate(result, context, [])['authorization']
    assert ordinary['status'] == 'Verification required'
    assert 'transplant evaluation' in ordinary['reason'].lower()
    transplant = evaluate(result, {**context, 'indication': 'transplant_evaluation'}, [])['authorization']
    assert transplant['status'] == 'Required'
    assert transplant['pa_approval'] == 'UNVERIFIED'


def test_selected_codes_and_units_are_rescoped_and_member_review_is_separate():
    result, context = case('Cigna', 'Cigna PPO', 'J0585', '64615')
    decisions = evaluate(result, context, [])
    assert [row['authorization']['status'] for row in decisions['procedures']] == ['Required', 'Required']
    assert all(row['authorization']['pa_approval'] == 'UNVERIFIED' for row in decisions['procedures'])
    changed = deepcopy(result)
    changed['codes'][0]['units'] = 40
    updated = evaluate(changed, context, [])
    assert updated['procedures'][0]['authorization']['applicable_scope']['units_by_code']['J0585'] == 40
    changed['price_range'] = {'lines': [{'id': '0', 'code': 'J0585', 'benefits': {'requirements': {
        'authorization': {'status': 'valid', 'cleared': True, 'reference': 'SYNTHETIC-APPROVAL',
                          'verified_at': '2026-10-14'}}}}]}
    partial = evaluate(changed, context, [])
    assert partial['procedures'][0]['authorization']['pa_approval'] == 'APPROVED'
    assert partial['procedures'][1]['authorization']['pa_approval'] == 'UNVERIFIED'
    assert partial['authorization']['pa_approval'] == 'UNVERIFIED'


def test_referral_on_file_is_distinct_from_published_required_rule():
    result, context = case('UnitedHealthcare', 'Navigate', '99203')
    result['price_range'] = {'lines': [{'id': '0', 'code': '99203', 'benefits': {'requirements': {
        'referral': {'status': 'valid', 'cleared': True, 'reference': 'SYNTHETIC-REFERRAL',
                     'verified_at': '2026-10-14'}}}}]}
    decision = evaluate(result, context, [])['referral']
    assert decision['status'] == 'Required'
    assert decision['referral_obtained'] == 'YES'
    changed_result = {**result, 'price_range': {'lines': []}}
    changed = evaluate(changed_result, {**context, 'diagnoses': ['SYNTHETIC-DX'],
                                 'rendering_npi': '3333333333'}, [])['referral']
    assert changed['referral_obtained'] == 'UNKNOWN'
    assert changed['applicable_scope']['diagnoses'] == ['SYNTHETIC-DX']
    assert changed['applicable_scope']['rendering_npi'] == '3333333333'
    assert evaluate(changed_result, {**context, 'plans': ['NexusACO OA']}, [])['referral']['status'] == 'Not required'


@pytest.mark.parametrize('recorded,display', [
    ('pending', 'PENDING'), ('denied', 'DENIED'), ('expired', 'EXPIRED'),
])
def test_member_authorization_state_does_not_change_the_published_rule(recorded, display):
    result, context = case('Cigna', 'Cigna PPO', 'J0585')
    result['price_range'] = {'lines': [{'id': '0', 'code': 'J0585', 'benefits': {'requirements': {
        'authorization': {'status': recorded, 'cleared': False, 'reference': 'SYNTHETIC-DECISION',
                          'verified_at': '2026-10-14'}}}}]}
    authorization = evaluate(result, context, [])['authorization']
    assert authorization['status'] == 'Required'
    assert authorization['pa_approval'] == display


def test_published_rule_expires_and_delegation_does_not_inherit_it():
    result, context = case('UnitedHealthcare', 'Navigate', '99203')
    assert evaluate(result, context, [])['referral']['status'] == 'Required'
    assert evaluate(result, {**context, 'service_date': '2027-01-01'}, [])['referral']['status'] == 'Verification required'
    assert evaluate(result, {**context, 'payer_names': ['UnitedHealthcare', 'WellMed']}, [])['referral']['status'] == 'Verification required'


def test_emg_lcd_is_not_authorization_and_each_code_is_checked():
    result, context = case('Traditional Medicare', 'Original Medicare', '95910', '95886')
    decisions = evaluate(result, context, [])
    for line in decisions['procedures']:
        assert line['authorization']['status'] == 'Verification required'
        assert 'medical necessity and frequency' in line['authorization']['reason']


def test_bluecard_requires_home_plan_before_host_plan_rules():
    result, context = case('BCBSTX', 'Participating out-of-state BlueCard/BCBS networks', 'J0585')
    decisions = evaluate(result, context, [])
    assert decisions['authorization']['status'] == 'Verification required'
    assert 'home plan' in decisions['authorization']['reason'].lower()
    assert not any(source.get('source_type') == 'official_published_rule'
                   for source in decisions['authorization']['sources'])


def test_pending_referral_is_not_an_obtained_referral():
    result, context = case('UnitedHealthcare', 'Navigate', '99203')
    result['price_range'] = {'lines': [{'id': '0', 'code': '99203', 'benefits': {'requirements': {
        'referral': {'status': 'pending', 'cleared': False, 'reference': 'SYNTHETIC-PENDING',
                     'verified_at': '2026-10-14'}}}}]}
    referral = evaluate(result, context, [])['referral']
    assert referral['status'] == 'Required'
    assert referral['referral_obtained'] == 'NO'


def test_prudent_buyer_group_office_99203_needs_no_referral_or_pa():
    result, context = case('BCBSTX', 'PPO PRUDENT BUYER INCENTIVE', '99203', day='2026-11-06')
    context['group_number'] = '174302MCAF'
    decisions = evaluate(result, context, [])['procedures'][0]
    assert decisions['referral']['status'] == 'Not required'
    assert decisions['authorization']['status'] == 'Not required'
    assert decisions['authorization']['sources'][0]['source_type'] == 'clinic_confirmation'
    for changes in ({'group_number': 'OTHER'}, {'pos': '22'},
                    {'plans': ['PPO OTHER']}, {'service_date': '2027-01-01'}):
        other = evaluate(result, {**context, **changes}, [])['procedures'][0]
        assert other['authorization']['status'] != 'Not required'


def test_bcbstx_explicit_payer_ppo_technical_plan_clears_routine_specialist_referral():
    result, context = case('Blue Cross Blue Shield Tx', 'PREFERRED_PROVIDER_ORG_(PPO)', '99213',
                           day='2026-12-21')
    assert evaluate(result, context, [])['referral']['status'] == 'Not required'
    result['benefits']['plan_details'] = {'verification_payer': {'name': 'Example Blue home plan', 'payer_id': '123'}}
    source = evaluate(result, context, [])['referral']['sources'][0]['url']
    assert 'bluecard-program-prov-manual' in source
    result['price_range'] = {'lines': [{'id': '0', 'code': '99213', 'benefits': {
        'requirements': {'referral': {'payer_signal': 'required'}}}}]}
    assert evaluate(result, context, [])['referral']['status'] == 'Required'
    result.pop('price_range')
    assert evaluate(result, {**context, 'plans': ['Medicare Advantage PPO']}, [])['referral']['status'] != 'Not required'


@pytest.mark.parametrize('code',[str(code) for code in range(95907,95914)])
def test_bcbstx_ppo_ncs_direct_access_referral_and_nonexhaustive_authorization_list(code):
    result, context = case('BCBSTX', 'PREFERRED PROVIDER OPTION MEDICAL', code, day='2026-12-30')
    decisions = evaluate(result, {**context,'pos':'11'}, [])
    assert decisions['referral']['status']=='Not required'
    assert decisions['authorization']['status']=='Verification required'
    assert any(s.get('provider_contact')=='800-451-0287' for s in decisions['authorization']['sources'])
    result['benefits']['network_status']='out_of_network'
    assert evaluate(result,{**context,'pos':'11'},[])['referral']['status']!='Not required'


def test_bcbstx_ppo_combined_diagnostic_visit_has_one_authorization_dependency():
    from app.insurance import prebooking_booking
    result, context = case("BCBSTX", "PREFERRED PROVIDER OPTION MEDICAL", "95907", "95886", day="2026-12-24")
    evidence = evaluate(result, context, [])
    assert evidence["referral"]["status"] == "Not required"
    assert evidence["authorization"]["status"] == "Verification required"
    rows = {row["id"]: {"benefits": {"active": True, "service_coverage_confirmed": True}} for row in result["codes"]}
    reasons = prebooking_booking._service_checks(result["codes"], {"priced_rows": rows, "requirement_evidence": evidence}, "in_network")
    assert len(reasons) == 1 and "800-451-0287" in reasons[0] and "95907 and 95886" in reasons[0]
    for changes in ({"pos": "22"}, {"plans": ["HMO"]}):
        assert evaluate(result, {**context, **changes}, [])["referral"]["status"] != "Not required"


@pytest.mark.parametrize("office", ["99204", "99213"])
def test_combined_bcbstx_office_and_testing_keeps_only_diagnostic_authorization_question(office):
    from app.insurance import prebooking_booking
    result, context = case("BCBSTX", "Blue Choice PPO", office, "95907", "95886", day="2026-12-24")
    evidence = evaluate(result, context, [])
    assert evidence["referral"]["status"] == "Not required"
    rows = {row["id"]: {"benefits": {"active": True, "service_coverage_confirmed": True}} for row in result["codes"]}
    checks = prebooking_booking._service_checks(result["codes"], {"priced_rows": rows, "requirement_evidence": evidence}, "in_network")
    assert len(checks) == 1 and "95907 and 95886" in checks[0] and office not in checks[0]
    rows["0"]["benefits"]["requirements"] = {"authorization": {"payer_signal": "required"}}
    checks = prebooking_booking._service_checks(result["codes"], {"priced_rows": rows, "requirement_evidence": evidence}, "in_network")
    assert any(office in question for question in checks)


def test_mixed_ppo_office_and_eeg_use_separate_scheduling_and_research_scopes():
    from app.insurance import prebooking_booking, prebooking_financial_tools, prebooking_payer_call
    result, context = case("BCBSTX", "PREFERRED PROVIDER OPTION PLUS MEDICAL", "95724", "99204", day="2026-12-31")
    rows = {"0": {"benefits": {"active": True}}, "1": {"benefits": {"active": True,
            "service_coverage_confirmed": True, "copay_cents": 4000, "oop_remaining_cents": 384316}}}
    scope = {"priced_rows": rows, "requirement_evidence": evaluate(result, context, [])}
    lines = result["codes"]
    checks = prebooking_booking._service_checks(lines, scope, "in_network")
    assert len(checks) == 2 and all("95724" in check for check in checks)
    assert all("referral" not in check for check in checks)
    assert any("authorization" in check for check in checks)
    assert any("coverage" in check for check in checks)
    from app.insurance import prebooking_service_research, stedi_cpt_authorization
    facts = stedi_cpt_authorization.inquiry_facts({"x12": "EB*CB**********U*Y*CJ:95724~"})
    research = prebooking_service_research.review({"_pricing_scope": scope, "network_status": "in_network"},
        {"_prebooking_inquiry_facts": facts}, lines[:1], "2026-12-31", {"place_of_service": "11"})
    [service] = research["services"]
    assert service["inquiry"]["scope"] == "authorization_only"
    assert service["inquiry"]["authorization"] == "unknown"
    assert service["coverage"] is None
    assert service["referral"]["status"] == "Not required"
    assert service["authorization"]["status"] == "Verification required"
    assert service["authorization"]["member_check"] is True
    from app.insurance import prebooking_benefit_review
    assert prebooking_benefit_review.display_estimate_issues(
        ["Please enter rate for CPT 95724 from the BCBSTX fee schedule."], ["clinic_rate"]
    ) == ["No fee found for CPT 95724 in the BCBSTX fee schedule."]
    estimate = {"_pricing_scope": scope, "collection": {"basis": "independent_component", "amount_cents": 4000, "decision": "partial"},
                "financial_gaps": ["cost_sharing", "deductible", "out_of_pocket", "payer_requirements"]}
    assert prebooking_financial_tools.pending_service_lines(lines, estimate, set()) == lines[:1]
    assert prebooking_payer_call._unresolved_services(estimate, lines) == lines[:1]
    estimate["lines"] = [{**line, **rows[line["id"]]} for line in lines]
    estimate["lines"][1]["allowed_cents"] = 15160
    estimate["financial_gaps"].append("clinic_rate")
    call = prebooking_payer_call.guidance(estimate, {"displayName": "BCBSTX", "stediId": "QDTRP"},
                                         lines, "2026-12-31", pos="11")
    assert "95724" in call["script"] and "99204" not in call["script"]
    steps = prebooking_payer_call.next_steps(estimate, call)
    rate = next(step["action"] for step in steps if step["why"] == "clinic_rate")
    assert "95724" in rate and "99204" not in rate
    rows["1"]["benefits"]["requirements"] = {"authorization": {"payer_signal": "required"}}
    assert prebooking_financial_tools.pending_service_lines(lines, estimate, set()) == lines
    assert prebooking_payer_call._unresolved_services(estimate, lines) == lines
    del rows["1"]["benefits"]["requirements"]
    for change in ({"service_date": "2027-01-01"}, {"pos": "22"}, {"plans": ["HMO"]}):
        scope["requirement_evidence"] = evaluate(result, {**context, **change}, [])
        checks = prebooking_booking._service_checks(lines, scope, "in_network")
        assert any("99204" in check and "authorization" in check for check in checks)
        assert any("95724" in check and "referral" in check for check in checks)
