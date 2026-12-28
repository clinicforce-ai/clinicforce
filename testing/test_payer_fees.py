"""Synthetic checks for the database-backed payer fee lookup."""
from datetime import date
from pathlib import Path
import sqlite3
from unittest.mock import patch

import pytest

from app.insurance import commercial, payer_fees
from app.insurance import collection_guidance
from app.api.routers import commercial_estimator  # noqa: F401
from app.api.routers.commercial_flow.commercial_previsit_pricing import _attach_previsit_pricing, _previsit_range


def test_sql_import_contains_approved_payers_and_only_verified_bcbstx_fallbacks():
    sql = (Path(__file__).resolve().parents[1] / 'scripts/sql/2026-11-13-payer-fee-schedules.sql').read_text()
    db = sqlite3.connect(':memory:')
    db.executescript(sql)
    rows = db.execute('SELECT payer_key, count(*) FROM payer_fee_schedule GROUP BY payer_key').fetchall()
    assert rows == [('cigna', 11), ('humana', 15), ('multiplan', 14), ('uhc', 17), ('wellpoint', 15)]
    for payer, code, expected in [
        ('cigna', '99203', 10117), ('cigna', '99204', 15113),
        ('wellpoint', '99204', 18049), ('uhc', '64611', 12013),
        ('humana', '99204', 17147), ('multiplan', '95912', 23123),
    ]:
        assert db.execute('SELECT allowed_cents FROM payer_fee_schedule WHERE payer_key=? AND code=?',
                          (payer, code)).fetchone() == (expected,)
    for payer, code in [('cigna', 'J0585'), ('cigna', '98006'),
                        ('multiplan', '64611'), ('multiplan', '95983')]:
        assert db.execute('SELECT allowed_cents FROM payer_fee_schedule WHERE payer_key=? AND code=?',
                          (payer, code)).fetchone() is None


class FakeDatabase:
    def __init__(self, rows):
        self.rows = rows
        self.params = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, _query, params):
        self.params = params
        return self

    def fetchall(self):
        return self.rows


@pytest.mark.parametrize(('payer', 'plan', 'expected'), [
    ('Cigna', 'Cigna Open Access Plus', ('cigna', 'commercial')),
    ('Wellpoint', 'Wellpoint Medicare Advantage PPO', ('wellpoint', 'advantage')),
    ('UnitedHealthcare', 'UnitedHealthcare Choice Plus', ('uhc', 'commercial')),
    ('Humana', 'Humana Medicare Advantage HMO', ('humana', 'medicare')),
    ('MultiPlan', 'MultiPlan PHCS PPO', ('multiplan', 'phcs')),
])
def test_selected_payer_categories(payer, plan, expected):
    key = payer_fees.payer_key(payer)
    assert (key, payer_fees.category(key, [plan])) == expected


def test_missing_or_mixed_product_never_chooses_a_schedule():
    assert payer_fees.category('cigna', []) is None
    assert payer_fees.category('uhc', ['UHC Choice Plus', 'UHC Medicare Advantage']) is None
    assert payer_fees.category('wellpoint', ['Wellpoint commercial PPO']) is None
    assert payer_fees.category('multiplan', ['MultiPlan PPO']) is None


def test_uhc_dual_complete_without_medicare_in_the_plan_name_has_no_commercial_schedule():
    names = ['TX UHC DUAL COMPLETE HMOPOS CO QMB H4514-024-000 W']
    assert payer_fees.schedule_for('United Healthcare', names) is None


def test_member_bound_uhc_choice_plus_network_can_select_commercial_fee_category():
    plan = {'names': [], 'network_names': ['UNITEDHEALTHCARE CHOICE PLUS'],
            'group_number': 'SYNTHETIC-GROUP', 'group_name': 'Synthetic employer benefit plan'}
    assert payer_fees.fee_schedule_products('United Healthcare', plan) == ['UnitedHealthcare Choice Plus']
    assert payer_fees.fee_schedule_products('United Healthcare',
        {**plan, 'group_name': 'Synthetic Medicare plan'}) == []
    assert payer_fees.fee_schedule_products('United Healthcare',
        {**plan, 'network_names': ['UNITEDHEALTHCARE CHOICE PLUS', 'Other network']}) == []
    assert payer_fees.fee_schedule_products('Humana', plan) == []


def test_humana_office_plan_uses_explicit_stedi_medicare_ppo_message():
    status = {'status': 'ACTIVE', 'service': {'system': 'STC', 'value': '30'},
              'planCoverageDescription': 'Humana Honor', 'messages': ['Medicare PPO']}
    payload = {'payer': {'name': {'organization': 'Humana'}},
               'plans': [{'benefits': {'statuses': [status]}}]}
    plan = commercial.plan_details(payload)
    assert plan['names'] == ['Humana Honor']
    assert payer_fees.fee_schedule_products('Humana', plan) == ['Humana Medicare Advantage PPO']
    assert payer_fees.schedule_for('Humana', payer_fees.fee_schedule_products('Humana', plan)) == ('humana', 'medicare')
    for altered in ({**status, 'messages': []}, {**status, 'status': 'INACTIVE'},
                    {**status, 'messages': ['Commercial PPO']}):
        other = commercial.plan_details({'plans': [{'benefits': {'statuses': [altered]}}]})
        assert payer_fees.fee_schedule_products('Humana', other) == ['Humana Honor']
    mixed = commercial.plan_details({'plans': [{'benefits': {'statuses': [status]}},
                                                {'name': 'Other medical product'}]})
    assert payer_fees.fee_schedule_products('Humana', mixed) != ['Humana Medicare Advantage PPO']


def test_humana_totalcomplete_hmo_uses_imported_99203_fee():
    status = {'status': 'ACTIVE_COVERAGE', 'service': {'system': 'STC', 'value': '30'},
              'insuranceType': 'HEALTH_MAINTENANCE_ORGANIZATION_HMO_MEDICARE_RISK'}
    plan = commercial.plan_details({'plans': [{'name': 'Humana TotalComplete',
                                               'benefits': {'statuses': [status]}}]})
    assert payer_fees.fee_schedule_products('Humana Health Plan', plan) == ['Humana Medicare Advantage HMO']
    assert payer_fees.schedule_for('Humana Health Plan', payer_fees.fee_schedule_products('Humana Health Plan', plan)) == ('humana', 'medicare')
    sql = (Path(__file__).resolve().parents[1] / 'scripts/sql/2026-11-13-payer-fee-schedules.sql').read_text()
    imported = sqlite3.connect(':memory:')
    imported.executescript(sql)
    row = imported.execute('''SELECT code, allowed_cents, source_reference, effective_from
        FROM payer_fee_schedule WHERE payer_key='humana' AND category='medicare' AND code='99203' ''').fetchone()
    db = FakeDatabase([dict(zip(('code', 'allowed_cents', 'source_reference', 'effective_from'), row))])
    benefits = {'plan_details': plan, 'identity': {'binding': 'synthetic-person'},
                'network_status': 'in_network'}
    inputs = {'service_date': '2026-11-17', 'place_of_service': '11',
              'rendering_provider': {'npi': '1234567890'}}
    line = {'id': 'office', 'code': '99203', 'units': 1, 'modifiers': []}
    with patch.object(payer_fees, 'active_schedule', return_value=True), \
         patch.object(payer_fees, '_connection', return_value=db):
        priced, issues = _previsit_range('synthetic-practice', inputs,
            {'rendering_provider': {'npi': '1234567890'}, 'payer_plan_bound': True},
            'synthetic-route', [line], benefits, payer_name='Humana Health Plan')
    assert priced['lines'][0]['allowed_cents'] == 11362
    assert priced['lines'][0]['allowed_basis'] == 'payer_fee_schedule'
    assert not issues


def test_saved_humana_hmo_rate_replaces_stale_rate_warning(monkeypatch):
    import hashlib
    from app.api.routers.commercial_flow import commercial_previsit_saved_pricing as saved

    raw = b'{}'
    plan = {'names': ['Humana TotalComplete'], 'medicare_hmo_evidence': 'synthetic-stc30'}
    result = {'payer': 'Humana Health Plan', 'service_date': '2026-11-17',
              'plan_details': {'stedi': plan}, 'identity': {'binding': 'synthetic-person'},
              'benefits': {'active': True, 'plan_details': {'names': plan['names']},
                           'network_status': 'in_network'},
              'codes': [{'id': 'office', 'code': '99203', 'units': 1}],
              'issues': ['The clinic contract or CPT rate changed since this saved estimate was calculated.'],
              'price_range': {'lines': [{'id': 'office', 'code': '99203'}]}}
    case = {'previsit_raw_object_key': 'synthetic-eligibility',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest(),
            'previsit_context': {'inputs': {'service_date': '2026-11-17'}, 'source': {}}}
    priced = {'complete': False, 'lines': [{'id': 'office', 'code': '99203',
        'allowed_cents': 11362, 'rate_resolution': {'status': 'RESOLVED'}}]}
    monkeypatch.setattr(saved._api.object_store, 'get_object_bytes', lambda _: raw)
    monkeypatch.setattr(saved, 'patient_plan_applies', lambda *_: True)
    monkeypatch.setattr(saved, '_payer_plan_pricing_source', lambda *args: {})
    monkeypatch.setattr(saved.payer_fees, 'active_schedule', lambda *_: True)
    def reprice(*args, **kwargs):
        assert args[5]['plan_details']['medicare_hmo_evidence'] == 'synthetic-stc30'
        return priced, ['Confirm the remaining individual deductible that applies to this visit.']
    monkeypatch.setattr(saved._api, '_previsit_range', reprice)
    saved._reprice_saved_new_network(result, case, 'synthetic-practice',
                                    {'id': 'route', 'display_name': 'Humana Health Plan'})
    assert result['price_range']['lines'][0]['allowed_cents'] == 11362
    assert result['issues'] == []


def test_older_saved_humana_hmo_reprices_from_verified_raw_status(monkeypatch):
    import hashlib
    import json
    from app.api.routers.commercial_flow import commercial_previsit_saved_pricing as saved

    office = {'service': {'system': 'STC', 'value': '98'},
              'network': {'indicator': 'IN_NETWORK'}, 'coverageLevel': 'INDIVIDUAL',
              'messages': ['PHYSICIAN OFFICE VISIT SPECIALIST']}
    payload = {'plans': [{'name': 'Humana TotalComplete', 'benefits': {'statuses': [
        {'status': 'ACTIVE_COVERAGE', 'service': {'system': 'STC', 'value': '30'},
         'insuranceType': 'HEALTH_MAINTENANCE_ORGANIZATION_HMO_MEDICARE_RISK'},
        {'status': 'ACTIVE_COVERAGE', 'service': {'system': 'STC', 'value': '98'}}],
        'coPayment': [{**office, 'amount': 15, 'timePeriod': 'VISIT'}],
        'coInsurance': [{**office, 'percent': 0}],
        'outOfPocket': [{'service': {'system': 'STC', 'value': '30'},
            'amount': 3310, 'timePeriod': 'REMAINING', 'coverageLevel': 'INDIVIDUAL',
            'network': {'indicator': 'IN_NETWORK'}}]}}]}
    raw = json.dumps(payload).encode()
    identity = {'status': 'matched', 'binding': 'synthetic-person', 'match_version': 2}
    old_plan = {'names': ['Humana TotalComplete']}
    benefits = commercial.normalize_stedi_271(payload, '98', False,
        service_date='2026-11-17', procedure_code='99203', office_visit=True,
        place_of_service='11', provider_specialties=['Neurology'])
    benefits.update(identity=identity, service_date_matches=True,
        network_status='in_network', network_source='clinic_library_contract',
        plan_details=old_plan.copy())
    result = {'payer': 'Humana Health Plan', 'service_date': '2026-11-17',
              'plan_details': {'stedi': old_plan.copy()}, 'identity': identity,
              'benefits': benefits,
              'nmct_fixed_office_copay_advance_enabled': True,
              'codes': [{'id': 'office', 'code': '99203', 'units': 1, 'modifiers': []}],
              'price_range': {'mode': 'services', 'lines': [{'id': 'office', 'code': '99203',
                  'units': 1, 'rate_resolution': {'status': 'RATE_UNAVAILABLE'}}]},
              'issues': ['The clinic contract or CPT rate changed since this saved estimate was calculated.']}
    case = {'previsit_raw_object_key': 'synthetic-eligibility',
            'previsit_raw_sha256': hashlib.sha256(raw).hexdigest(),
            'previsit_context': {'inputs': {'service_date': '2026-11-17',
                'place_of_service': '11', 'rendering_provider': {'npi': '1234567890'},
                'visit_type': 'new', 'reason': 'synthetic office visit'},
                'source': {'rendering_provider': {'npi': '1234567890',
                    'first_name': 'Synthetic', 'last_name': 'Specialist',
                    'roles': ['Neurology']}}}}
    monkeypatch.setattr(saved._api.object_store, 'get_object_bytes', lambda _: raw)
    monkeypatch.setattr(saved.payer_fees, 'active_schedule', lambda *_: True)
    db = FakeDatabase([{'code': '99203', 'allowed_cents': 11362,
        'source_reference': 'Synthetic clinic-approved Humana fee',
        'effective_from': date(2026, 11, 13)}])
    monkeypatch.setattr(saved.payer_fees, '_connection', lambda: db)
    monkeypatch.setattr(saved.group_contract_support, 'eligibility_route', lambda *args: None)
    from app.api.routers.commercial_flow import commercial_previsit_status as status
    saved.restore_saved_humana_hmo_product(result, case)
    status._recheck_saved_clinic_pricing(result, case, 'synthetic-practice')
    saved.refresh_saved_network_pricing(result, case, 'synthetic-practice',
        {'id': 'synthetic-route', 'display_name': 'Humana Health Plan'},
        ('in_network', 'clinic_library_contract'))
    assert result['price_range']['lines'][0]['rate_resolution']['status'] == 'RESOLVED'
    assert result['price_range']['lines'][0]['allowed_cents'] == 11362
    assert result['issues'] == []
    assert collection_guidance.build(result)['amount_cents'] == 1500


def test_saved_humana_hmo_does_not_restore_a_changed_payer_response(monkeypatch):
    import hashlib
    from app.api.routers.commercial_flow import commercial_previsit_saved_pricing as saved

    old_plan = {'names': ['Humana TotalComplete']}
    identity = {'status': 'matched', 'binding': 'synthetic-person', 'match_version': 2}
    result = {'payer': 'Humana Health Plan', 'plan_details': {'stedi': old_plan.copy()},
              'identity': identity, 'benefits': {'active': True,
                  'service_date_matches': True, 'identity': identity,
                  'plan_details': old_plan.copy()}}
    case = {'previsit_raw_object_key': 'synthetic-eligibility',
            'previsit_raw_sha256': hashlib.sha256(b'original').hexdigest(),
            'previsit_context': {'inputs': {'service_date': '2026-11-17'}}}
    monkeypatch.setattr(saved._api.object_store, 'get_object_bytes', lambda _: b'changed')
    saved.restore_saved_humana_hmo_product(result, case)
    assert result['plan_details']['stedi'] == old_plan
    assert result['benefits']['plan_details'] == old_plan


def test_uhc_network_only_product_prices_selected_televisit_from_database():
    line = {'id': 'office', 'code': '99213', 'units': 1, 'modifiers': []}
    benefits = {'plan_details': {'names': [], 'network_names': ['UNITEDHEALTHCARE CHOICE PLUS'],
        'group_number': 'SYNTHETIC-GROUP', 'group_name': 'Synthetic employer benefit plan'},
        'identity': {'binding': 'synthetic-person'}, 'network_status': 'in_network'}
    inputs = {'service_date': '2026-11-14', 'place_of_service': '10',
              'rendering_provider': {'npi': '1234567890'}}
    rate = {'id': 'db:99213', 'line_id': 'office', 'code': '99213', 'modifier': '',
            'allowed_cents': 8178, 'basis': 'payer_fee_schedule'}
    with patch.object(payer_fees, 'active_schedule', return_value=True), \
         patch.object(payer_fees, 'matching_rates', return_value=[rate]) as lookup, \
         patch('app.api.routers.commercial_flow.commercial_previsit_pricing._api._previsit_practice_path',
               side_effect=AssertionError('No clinic profile should be read')):
        priced, issues = _previsit_range('synthetic-practice', inputs,
            {'rendering_provider': {'npi': '1234567890'}, 'payer_plan_bound': True},
            'synthetic-route', [line], benefits, payer_name='United Healthcare')
    assert lookup.called
    assert priced['lines'][0]['allowed_cents'] == 8178
    assert not issues


def test_current_database_fee_and_fixed_uhc_office_copay_set_checkin_amount():
    identity = {'status': 'matched', 'match_version': 2, 'binding': 'synthetic-person'}
    benefits = {'active': True, 'service_date_matches': True, 'identity': identity,
        'network_status': 'in_network', 'network_source': 'clinic_library_contract',
        'copay_cents': 5000, 'copay_period': 'VISIT', 'deductible_applies': False,
        'coinsurance_percent': '0', 'oop_remaining_cents': 337064}
    line = {'id': 'suggested:99213', 'code': '99213', 'units': 1, 'modifiers': [],
            'allowed_cents': 8178, 'allowed_basis': 'payer_fee_schedule',
            'rate_resolution': {'status': 'RESOLVED'}, 'benefits': benefits,
            'calculation': {'patient_cents': 5000, 'plan_cents': 3178}}
    result = {'payer': 'United Healthcare', 'benefits': benefits, 'identity': identity,
        'service_selection_status': 'preview',
        'service_plan': {'recommended_ids': ['suggested:99213']},
        'codes': [{'id': 'suggested:99213', 'code': '99213', 'units': 1}],
        'price_range': {'mode': 'services', 'complete': True, 'conditional': False,
            'patient_min_cents': 5000, 'patient_max_cents': 5000, 'lines': [line]}}
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 5000
    assert guidance['basis'] == 'office_copay'
    line['allowed_basis'] = 'bcbstx_rate_fallback'
    assert collection_guidance.build(result)['amount_cents'] == 5000
    line['allowed_basis'] = 'payer_fee_schedule'
    line['rate_resolution']['status'] = 'RATE_UNAVAILABLE'
    assert collection_guidance.build(result)['amount_cents'] is None
    line['rate_resolution']['status'] = 'RESOLVED'
    benefits['network_source'] = None
    assert collection_guidance.build(result)['amount_cents'] is None


def test_lookup_uses_database_amount_and_leaves_missing_code_unpriced():
    db = FakeDatabase([{'code': '99203', 'allowed_cents': 10117,
                        'source_reference': 'BCBSTX synthetic fee row',
                        'effective_from': date(2026, 11, 13)}])
    lines = [{'id': 'office', 'code': '99203', 'units': 1, 'modifiers': []},
             {'id': 'missing', 'code': 'J0585', 'units': 1, 'modifiers': []},
             {'id': 'modified', 'code': '99203', 'units': 1, 'modifiers': ['25']}]
    with patch.object(payer_fees, '_connection', return_value=db):
        rates = payer_fees.matching_rates('cigna', 'commercial', '2026-11-14', lines,
            place_of_service='11', provider_npi='1234567890',
            patient_binding='synthetic-person', product_binding='synthetic-product')
    assert db.params[0:2] == ('cigna', 'commercial')
    assert set(db.params[2]) == {'99203', 'J0585'}
    assert len(rates) == 1
    assert rates[0]['allowed_cents'] == 10117
    assert rates[0]['basis'] == 'payer_fee_schedule'
    with patch.object(payer_fees, '_connection', return_value=db):
        assert payer_fees.matching_rates('cigna', 'commercial', '2026-11-14', lines,
            place_of_service='10', provider_npi='1234567890',
            patient_binding='synthetic-person', product_binding='synthetic-product') == []


def test_missing_insurer_cpt_uses_scoped_bcbstx_fee_and_retains_insurer_fee():
    codes = [{'id': 'ncs', 'code': '95908', 'units': 1, 'modifiers': []},
             {'id': 'emg', 'code': '95886', 'units': 1, 'modifiers': []}]
    identity = {'status': 'matched', 'match_version': 2, 'binding': 'synthetic-person'}
    benefits = {'plan_details': {'names': ['UnitedHealthcare Choice Plus']},
                'identity': identity, 'network_status': 'in_network',
                'network_source': 'clinic_library_contract',
                'active': True, 'coverage_level': 'individual', 'deductible_remaining_cents': 10000,
                'oop_remaining_cents': 50000, 'deductible_applies': True,
                'copay_cents': 0, 'copay_period': 'VISIT', 'coinsurance_percent': '20',
                'referral_signal': 'not_required', 'authorization_signal': 'not_required'}
    inputs = {'service_date': '2026-11-24', 'place_of_service': '11',
              'rendering_provider': {'npi': '1234567890'}}
    source = {'payer_plan_bound': True, 'rendering_provider': {'npi': '1234567890'}}
    insurer = {'id': 'uhc:95886', 'line_id': 'emg', 'code': '95886', 'modifier': '',
               'units': 1, 'allowed_cents': 8628, 'basis': 'payer_fee_schedule'}

    def bcbstx(reference, *_):
        reference['temporary_rate_reference'] = {'lines': [
            {'id': 'ncs', 'code': '95908', 'units': 1, 'modifiers': [],
             'unit_reference_cents': 10511, 'source_reference': 'library:synthetic-bcbstx'}]}

    with patch.object(payer_fees, 'active_schedule', return_value=True), \
         patch.object(payer_fees, 'matching_rates', return_value=[insurer]), \
         patch('app.api.routers.commercial_flow.commercial_previsit_rate_fallback._attach_temporary_blue_cross_rates',
               side_effect=bcbstx):
        priced, issues = _previsit_range('synthetic-practice', inputs, source,
            'synthetic-route', codes, benefits, payer_name='United Healthcare')
    assert [(line['code'], line['unit_allowed_cents'], line['allowed_basis'])
            for line in priced['lines']] == [
                ('95908', 10511, 'bcbstx_rate_fallback'),
                ('95886', 8628, 'payer_fee_schedule')]
    assert all(line['rate_resolution']['status'] == 'RESOLVED' for line in priced['lines'])
    assert not any('Please enter rate' in issue for issue in issues)
    assert priced['complete'] is True, [(line['code'], line['issues']) for line in priced['lines']]
    assert priced['allowed_max_cents'] == 19139
    assert priced['patient_max_cents'] == 11828
    result = {'payer': 'United Healthcare', 'benefits': benefits, 'identity': identity,
              'codes': codes, 'service_selection_status': 'selected', 'price_range': priced}
    assert collection_guidance.build(result)['amount_cents'] == 11828


def test_missing_both_rate_sources_names_cpt_and_insurer():
    code = {'id': 'ncs', 'code': '95908', 'units': 1, 'modifiers': []}
    benefits = {'plan_details': {'names': ['UnitedHealthcare Choice Plus']},
                'identity': {'binding': 'synthetic-person'}, 'network_status': 'in_network'}
    inputs = {'service_date': '2026-11-24', 'place_of_service': '11',
              'rendering_provider': {'npi': '1234567890'}}
    with patch.object(payer_fees, 'active_schedule', return_value=True), \
         patch.object(payer_fees, 'matching_rates', return_value=[]), \
         patch('app.api.routers.commercial_flow.commercial_previsit_rate_fallback._attach_temporary_blue_cross_rates'):
        priced, issues = _previsit_range('synthetic-practice', inputs,
            {'payer_plan_bound': True}, 'synthetic-route', [code], benefits,
            payer_name='United Healthcare')
    prompt = 'Please enter rate for CPT 95908 from the United Healthcare fee schedule.'
    assert prompt in issues
    assert prompt in priced['lines'][0]['issues']
    assert priced['lines'][0]['rate_resolution']['status'] == 'RATE_UNAVAILABLE'


def test_office_bcbstx_fee_does_not_price_a_telehealth_visit():
    code = {'id': 'office', 'code': '99203', 'units': 1, 'modifiers': []}
    inputs = {'service_date': '2026-11-24', 'place_of_service': '10',
              'rendering_provider': {'npi': '1234567890'}, 'telehealth': True}
    benefits = {'network_status': 'in_network', 'plan_details': {'names': ['Cigna OAP']}}

    def office_reference(reference, *_):
        reference['temporary_rate_reference'] = {'reference_place_of_service': '11',
            'lines': [{'id': 'office', 'code': '99203', 'units': 1, 'modifiers': [],
                       'unit_reference_cents': 10117, 'source_reference': 'library:synthetic-office'}]}

    with patch.object(payer_fees, 'active_schedule', return_value=True), \
         patch.object(payer_fees, 'matching_rates', return_value=[]), \
         patch('app.api.routers.commercial_flow.commercial_previsit_rate_fallback._attach_temporary_blue_cross_rates',
               side_effect=office_reference):
        priced, issues = _previsit_range('synthetic-practice', inputs,
            {'payer_plan_bound': True}, 'synthetic-route', [code], benefits,
            payer_name='Cigna')
    assert priced['lines'][0]['rate_resolution']['status'] == 'RATE_UNAVAILABLE'
    assert 'Please enter rate for CPT 99203 from the Cigna fee schedule.' in issues


@pytest.mark.parametrize(('payer', 'plan'), [
    ('Cigna', 'Cigna Open Access Plus'),
    ('Wellpoint', 'Wellpoint Medicare Advantage PPO'),
    ('UnitedHealthcare', 'UnitedHealthcare Choice Plus'),
    ('Humana', 'Humana Medicare Advantage HMO'),
    ('MultiPlan', 'MultiPlan PHCS PPO'),
])
def test_previsit_uses_database_schedule_without_contract_profile(payer, plan):
    line = {'id': 'office', 'code': '99204', 'units': 1, 'modifiers': []}
    benefits = {'plan_details': {'names': [plan]}, 'identity': {'binding': 'synthetic-person'},
                'network_status': 'in_network'}
    inputs = {'service_date': '2026-11-14', 'place_of_service': '11',
              'rendering_provider': {'npi': '1234567890'}}
    rate = {'id': 'db:99204', 'line_id': 'office', 'code': '99204', 'modifier': '',
            'allowed_cents': 15113, 'basis': 'payer_fee_schedule'}
    with patch.object(payer_fees, 'active_schedule', return_value=True), \
         patch('app.api.routers.commercial_flow.commercial_previsit_pricing.payer_fees.matching_rates',
               return_value=[rate]) as lookup, \
         patch('app.api.routers.commercial_flow.commercial_previsit_pricing._api.visit_estimate.price_lines',
               return_value={'complete': False, 'lines': []}) as price:
        _, issues = _previsit_range('synthetic-practice', inputs,
            {'rendering_provider': {'npi': '1234567890'}, 'payer_plan_bound': True},
            'synthetic-route', [line], benefits, payer_name=payer)
    assert lookup.called
    assert price.call_args.args[1] == [rate]
    assert not issues


@pytest.mark.parametrize(('payer', 'plan', 'code', 'expected'), [
    ('Cigna', 'Cigna Open Access Plus', '99204', 15113),
    ('Wellpoint', 'Wellpoint Medicare Advantage PPO', '99204', 18049),
    ('UnitedHealthcare', 'UnitedHealthcare Choice Plus', '64611', 12013),
    ('Humana', 'Humana Medicare Advantage HMO', '99204', 17147),
    ('MultiPlan', 'MultiPlan PHCS PPO', '95912', 23123),
])
def test_selected_visit_prices_from_imported_database_row(payer, plan, code, expected):
    sql = (Path(__file__).resolve().parents[1] / 'scripts/sql/2026-11-13-payer-fee-schedules.sql').read_text()
    imported = sqlite3.connect(':memory:')
    imported.executescript(sql)
    key = payer_fees.payer_key(payer)
    row = imported.execute('''SELECT code, allowed_cents, source_reference, effective_from
        FROM payer_fee_schedule WHERE payer_key=? AND code=?''', (key, code)).fetchone()
    db = FakeDatabase([dict(zip(('code', 'allowed_cents', 'source_reference', 'effective_from'), row))])
    benefits = {'plan_details': {'names': [plan]}, 'identity': {'binding': 'synthetic-person'},
                'network_status': 'in_network'}
    inputs = {'service_date': '2026-11-14', 'place_of_service': '11',
              'rendering_provider': {'npi': '1234567890'}}
    line = {'id': 'selected', 'code': code, 'units': 1, 'modifiers': []}
    with patch.object(payer_fees, 'active_schedule', return_value=True), \
         patch.object(payer_fees, '_connection', return_value=db):
        priced, issues = _previsit_range('synthetic-practice', inputs,
            {'rendering_provider': {'npi': '1234567890'}, 'payer_plan_bound': True},
            'synthetic-route', [line], benefits, payer_name=payer)
    assert priced['lines'][0]['allowed_cents'] == expected
    assert priced['lines'][0]['allowed_basis'] == 'payer_fee_schedule'
    assert not issues


def test_uhc_choice_epo_fee_schedule_keeps_clinic_network_decision(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_pricing as pricing

    agreement = {'id': 'synthetic-uhc-agreement', 'kind': 'contract',
                 'payer': 'UnitedHealthcare', 'effective_from': '2026-01-01'}
    connection = {'id': 'synthetic-uhc-route', 'stedi_payer_id': '87726',
                  'display_name': 'UnitedHealthcare', 'status': 'staff_guidance_enabled'}
    monkeypatch.setattr(pricing._api.staff_store, 'list_library', lambda _: [agreement])
    monkeypatch.setattr(pricing._api.commercial_store, 'list_connections', lambda _: [connection])
    monkeypatch.setattr(pricing.library_network_exclusions, 'applicable_exclusion', lambda *args: None)
    monkeypatch.setattr(pricing.payer_fees, 'schedule_for_service', lambda *args: ('uhc', 'commercial'))
    monkeypatch.setattr(pricing, '_attach_temporary_uhc_rates', lambda *args: None)
    monkeypatch.setattr(pricing.payer_fees, 'matching_rates', lambda *args, **kwargs: [{
        'id': 'synthetic-fee', 'line_id': 'office', 'code': '99203', 'modifier': '',
        'units': 1, 'allowed_cents': 10036, 'basis': 'payer_fee_schedule',
        'source_reference': 'Synthetic clinic fee'}])
    result = {'payer': 'UnitedHealthcare', 'codes': [{'id': 'office', 'code': '99203', 'units': 1}],
              'issues': [], 'service_date': '2026-11-14', 'service_selection_status': 'selected',
              'selected_ids': ['office']}
    identity = {'status': 'matched', 'binding': 'synthetic-person', 'match_version': 2}
    benefits = {'network_status': 'unknown', 'active': True, 'service_date_matches': True,
                'identity': identity, 'coverage_level': 'individual',
                'plan_details': {'names': ['CHOICE EPO']}, 'copay_cents': 3000,
                'copay_period': 'VISIT', 'deductible_applies': False,
                'deductible_remaining_cents': 0, 'coinsurance_percent': '0',
                'oop_remaining_cents': 0, 'oop_annual_cents': 240000,
                'has_secondary': False, 'cost_share': 'copay'}
    _attach_previsit_pricing(result, 'primary',
        {'service_date': '2026-11-14', 'place_of_service': '11',
         'rendering_provider': {'npi': '1234567890'}},
        {'plan': 'CHOICE EPO', 'payer_plan_bound': True,
         'payer_plan_names': ['CHOICE EPO'],
         'rendering_provider': {'npi': '1234567890'}}, '87726', benefits)
    result.update(benefits=benefits, identity=identity)
    guidance = collection_guidance.build(result)
    assert benefits['network_source'] == 'clinic_library_contract'
    assert benefits['network_status'] == 'in_network'
    assert result['network_evidence']['document_id'] == agreement['id']
    assert result['price_range']['complete'] is True
    assert result['price_range']['allowed_min_cents'] == 10036
    assert result['price_range']['patient_min_cents'] == 0
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'out_of_pocket_limit'


@pytest.mark.parametrize('date_match', [None, False])
def test_choice_plus_emg_with_unresolved_other_coverage_shows_fees_without_a_charge(date_match):
    from app.insurance import arrival_zero_default, encounter_summary

    codes = [{'id': 'ncs', 'code': '95908', 'units': 1}, {'id': 'emg', 'code': '95886', 'units': 1}]
    identity = {'status': 'matched', 'match_version': 2, 'binding': 'synthetic-person'}
    benefits = {'plan_details': {'names': ['UNITEDHEALTHCARE CHOICE PLUS']},
                'identity': identity, 'active': True, 'has_secondary': True,
                'coverage_evidence': {'status': 'ACTIVE'}, 'service_date_matches': date_match,
                'network_status': 'in_network', 'network_source': 'clinic_library_contract',
                'copay_cents': 0, 'coinsurance_percent': '10', 'deductible_applies': False}
    inputs = {'service_date': '2026-12-17', 'place_of_service': '11',
              'rendering_provider': {'npi': '1234567890'}}
    source = {'payer_plan_bound': False, 'rendering_provider': inputs['rendering_provider']}
    database = FakeDatabase([{'code': '95886', 'allowed_cents': 9000,
                              'source_reference': 'Synthetic UHC schedule', 'effective_from': date(2026, 11, 13)}])

    def bcbstx(reference, *_):
        reference['temporary_rate_reference'] = {'reference_place_of_service': '11', 'lines': [
            {'id': 'ncs', 'code': '95908', 'units': 1, 'modifiers': [],
             'unit_reference_cents': 10000, 'source_reference': 'library:synthetic-bcbstx'}]}

    with patch.object(payer_fees, 'active_schedule', return_value=True), \
         patch.object(payer_fees, '_connection', return_value=database), \
         patch.object(commercial_estimator.network_participation, 'is_nmct_practice', return_value=True), \
         patch('app.api.routers.commercial_flow.commercial_previsit_rate_fallback._attach_temporary_blue_cross_rates',
               side_effect=bcbstx):
        priced, _ = _previsit_range('synthetic-practice', inputs, source, 'synthetic-route', codes,
                                   benefits, payer_name='UnitedHealthcare Group Medicare Advantage (PPO)')
    result = {'payment_mode': 'insurance', 'payer': 'United Healthcare', 'benefits': benefits,
              'service_date': inputs['service_date'], 'checked_at': '2026-12-17T10:00:00Z',
              'eligibility_request_state': 'complete', 'codes': codes, 'price_range': priced,
              'appointment_context': {'place_of_service': '11'}, 'nmct_fixed_office_copay_advance_enabled': True}
    guidance = arrival_zero_default.apply(result, collection_guidance.build(result))
    assert priced.get('patient_max_cents') is None
    assert not any('Group Medicare Advantage' in issue for line in priced['lines'] for issue in line['issues'])
    if date_match is False:
        assert [line['allowed_cents'] for line in priced['lines']] == [None, None]
        assert guidance['amount_cents'] is None
        return
    assert [(line['allowed_cents'], line['allowed_basis']) for line in priced['lines']] == [
        (10000, 'bcbstx_rate_fallback'), (9000, 'payer_fee_schedule')]
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert guidance['amount_cents'] is None and summary['collect_today_cents'] is None
    assert summary['integrity_error'] is None


@pytest.mark.parametrize('payer,expected', [('Cigna', None), ('UnitedHealthcare', None),
                                             ('Humana', ('humana', 'medicare')), ('Aetna', None)])
@pytest.mark.parametrize('evidence', ['medicare_ppo_evidence', 'medicare_hmo_evidence'])
def test_program_evidence_cannot_price_a_commercial_schedule(payer, expected, evidence):
    from app.insurance import aetna_fees

    plan = {'names': ['Example Plus'], evidence: 'active-medical-row'}
    names = payer_fees.fee_schedule_products(payer, plan)
    assert payer_fees.schedule_for(payer, names) == expected
    if payer == 'Aetna':
        assert aetna_fees.category(payer, names) == 'advantage'


@pytest.mark.parametrize('name,expected', [
    ('Aetna Medicare Signature (PPO)', True), ('Aetna Medicare Value Plus (PPO)', True),
    ('Medicare Supplement PPO', False), ('Original Medicare', False), ('Medicare Part D', False),
    ('Commercial PPO', False)])
def test_medicare_product_recognition(name, expected):
    from app.insurance import insurance_product
    assert insurance_product.is_medicare_advantage([name]) is expected
    assert not insurance_product.is_medicare_advantage([name, 'Another plan'])


def test_current_medicare_evidence_overrides_cached_choice_plus(monkeypatch):
    monkeypatch.setattr(payer_fees, 'active_schedule', lambda *_: True)
    result = {'payer': 'UnitedHealthcare', 'umr_choice_plus_pricing': True,
              'service_date': '2026-12-27', 'benefits': {'plan_details': {
                  'names': ['Example Plus'], 'medicare_ppo_evidence': 'active-medical-row'}}}
    assert payer_fees.schedule_for_result(result) is None


def test_uhc_emg_reference_share_reprices_each_level_without_authorizing_collection(monkeypatch):
    from app.api.routers.commercial_flow import commercial_previsit_rate_reference as ref
    from app.insurance.network_participation import NMCT_PRACTICE_ID

    identity = {'status': 'matched', 'match_version': 2, 'binding': 'synthetic'}
    terms = {'active': True, 'coverage_level': 'individual', 'network_status': 'in_network',
             'network_source': 'clinic_library_contract', 'service_coverage_confirmed': True,
             'copay_cents': 0, 'copay_id': 'copay', 'coinsurance_id': 'percent',
             'coinsurance_percent': '20', 'deductible_applies': False, 'deductible_waiver_ids': ['waiver']}
    inputs = {'service_date': '2026-12-10', 'place_of_service': '11', 'rendering_provider': {'npi': 'synthetic'}}
    source = {'active_coverages': 1}
    result = {'payer': 'United Healthcare', 'identity': identity, 'service_date': inputs['service_date'],
              'payment_mode': 'insurance', 'eligibility_request_state': 'complete', 'ecw_coverage_active': True,
              'benefits': {**terms, 'identity': identity, 'plan_details': {'names': ['CHOICE EPO']}},
              'collection_guidance': {'amount_cents': 0, 'basis': 'claim_after_service'}}
    monkeypatch.setattr(payer_fees, 'active_schedule', lambda *_: True)
    amounts = {'95886': 8000, '99213': 9000, '99214': 12000}
    monkeypatch.setattr(payer_fees, 'matching_rates', lambda *args, **kwargs: [
        {'line_id': row['id'], 'allowed_cents': amounts[row['code']]}
        for row in args[3] if row['code'] in amounts])

    def fallback(reference, *_):
        reference['temporary_rate_reference'] = {'lines': [
            {'id': line['id'], 'unit_reference_cents': 10511, 'source_reference': 'library:synthetic'}
            for line in reference['codes']]}

    monkeypatch.setattr(ref, '_attach_temporary_blue_cross_rates', fallback)
    for codes, expected in [(('95908', '95885'), 4204), (('95910', '95886', '99213'), 5502),
                            (('95910', '95886', '99214'), 6102)]:
        result['separate_em_planned'] = len(codes) == 3
        result['codes'] = [{'id': code, 'code': code, 'units': 1} for code in codes]
        lines = [{**row, 'benefits': {**terms, 'resolved_service_type': '98' if row['code'].startswith('992') else '73'}}
                 for row in result['codes']]
        result['price_range'] = {'mode': 'services', 'lines': lines, 'complete': False}
        ref.attach_visit_fee_estimate(result, NMCT_PRACTICE_ID, inputs, source)
        assert result['emg_fee_estimate']['coinsurance_cents'] == expected
        assert result['visit_fee_estimate']['remaining_cents'] == expected
        assert result['collection_guidance']['amount_cents'] == 0
        assert not result['price_range']['complete']
    result['benefits']['oop_remaining_cents'] = 1000
    ref.attach_visit_fee_estimate(result, NMCT_PRACTICE_ID, inputs, source,
                                  {'payments': {'reference': 'receipt', 'amount_cents': 200}})
    assert result['visit_fee_estimate']['remaining_cents'] == 800
    assert result['visit_fee_estimate']['oop_reduction_cents'] == 5102
    assert result['visit_fee_estimate']['payments_cents'] == 200
    lines[-1]['benefits']['resolved_service_type'] = '73'
    ref.attach_visit_fee_estimate(result, NMCT_PRACTICE_ID, inputs, source)
    assert 'emg_fee_estimate' not in result
    lines[-1]['benefits']['resolved_service_type'] = '98'
    result['benefits']['service_date_matches'] = False
    ref.attach_visit_fee_estimate(result, NMCT_PRACTICE_ID, inputs, source)
    assert 'emg_fee_estimate' not in result


def test_non_emg_clinic_fee_conditional_share_uses_own_category_and_no_unverified_payment():
    from app.api.routers.commercial_flow.commercial_previsit_rate_reference import attach_visit_fee_estimate
    identity = {'status': 'matched', 'match_version': 2, 'binding': 'synthetic'}
    benefits = {'active': True, 'network_status': 'in_network', 'network_source': 'clinic_library_contract',
                'identity': identity, 'coverage_level': 'individual', 'service_coverage_confirmed': True,
                'resolved_service_type': '98', 'copay_cents': 0, 'copay_id': 'copay',
                'coinsurance_percent': '15', 'coinsurance_id': 'percent',
                'deductible_applies': False, 'deductible_waiver_ids': ['waiver']}
    code = {'id': 'office', 'code': '99214', 'units': 1}
    line = {**code, 'benefits': benefits, 'unit_allowed_cents': 12345, 'allowed_basis': 'clinic_contract',
            'rate_resolution': {'status': 'RESOLVED'}}
    inputs = {'service_date': '2026-12-10', 'place_of_service': '11', 'rendering_provider': {'npi': 'synthetic'}}
    result = {'payer': 'Example Health', 'identity': identity, 'service_date': inputs['service_date'],
              'payment_mode': 'insurance', 'eligibility_request_state': 'complete', 'ecw_coverage_active': True,
              'benefits': benefits, 'codes': [code], 'price_range': {'mode': 'services', 'lines': [line]}}
    source = {'active_coverages': 1}
    attach_visit_fee_estimate(result, 'clinic', inputs, source, {'payments': {'amount_cents': 700}})
    assert result['visit_fee_estimate']['remaining_cents'] == 1852
    assert 'emg_fee_estimate' not in result
    benefits['copay_cents'] = 2500
    attach_visit_fee_estimate(result, 'clinic', inputs, source)
    assert 'visit_fee_estimate' not in result
