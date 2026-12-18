from copy import deepcopy

import pytest

from app.api.routers import commercial_estimator as api
from app.api.routers.commercial_flow.commercial_saved_cash import apply_nmct_cash_televisit
from app.insurance import collection_guidance, cpt_policy, encounter_summary


def visit():
    day = '2026-10-19'
    code = {'id': 'cash:99213', 'code': '99213', 'source': 'Practice cash schedule',
            'description': 'Established consultation', 'units': 1, 'modifiers': []}
    result = {'service_date': day, 'payment_mode': 'cash', 'benefits': {}, 'codes': [],
              'available_codes': [code], 'selected_ids': [], 'service_selection_status': 'preview',
              'service_plan': {'kind': 'other', 'selection_source': 'suggested'},
              'price_range': {'mode': 'services', 'lines': [], 'cash_complete': False}}
    source = {'coverage_retrieval': {'status': 'empty'}, 'active_coverages': 0,
              'recent_completed_appointments': [{'date': '2026-10-02', 'status': 'finished',
                                                 'visit_type': 'new', 'coded_services': []}]}
    inputs = {'service_date': day, 'appointment_type': 'Televisit',
              'appointment_reason': 'To discuss results', 'reason': 'Reason: To discuss results; Visit type: Televisit',
              'place_of_service': '11', 'lines': []}
    schedule = {'id': 'schedule', 'filename': 'other-price-document.csv', 'effective_from': '2026-09-04',
                'rows': [{'code': '99213', 'cash_cents': 15000, 'price_kind': 'per_unit',
                          'schedule_filename': 'clinic-cash.csv', 'schedule_id': 'office-price-schedule'}]}
    return result, inputs, source, schedule


@pytest.mark.parametrize('paid', [0, 5000])
def test_saved_empty_coverage_results_televisit_cash_quote(monkeypatch, paid):
    result, inputs, source, schedule = visit()
    monkeypatch.setattr(api.network_participation, 'is_nmct_practice', lambda _: True)
    monkeypatch.setattr(api.staff_store, 'list_library', lambda _: [])
    monkeypatch.setattr(api.practice_prices, 'current', lambda *_: schedule)
    monkeypatch.setattr(cpt_policy, 'load_for_request', lambda _: None)
    review = {'payments': {'amount_cents': paid, 'reference': 'synthetic-receipt'}} if paid else {}
    case = {'previsit_context': {'result': result, 'source': source, 'inputs': inputs},
            'visit_review': review, 'previsit': {'request_state': 'not_requested'}}
    before = deepcopy(case)
    projected = api._previsit_result(case, 'nmct')
    assert projected['payment_mode'] == 'cash'
    assert projected['selected_ids'] == ['cash:99213']
    assert projected['price_range']['cash_min_cents'] == 15000
    assert projected['cash_quote']['source'] == 'clinic-cash.csv'
    assert projected['practice_cash_source']['version'] == 'office-price-schedule'
    assert projected['collection_guidance']['amount_cents'] == 15000 - paid
    assert projected['encounter_summary']['collect_today_cents'] == 15000 - paid
    assert projected['encounter_summary']['integrity_error'] is None
    assert case == before


@pytest.mark.parametrize('blocked', ['insurance', 'missing_history', 'procedure', 'other_clinic',
                                    'cleared_selection', 'conflicting_price', 'other_service_issue', 'active_coverage'])
def test_cash_televisit_keeps_unsupported_scenarios_unpriced(monkeypatch, blocked):
    result, inputs, source, schedule = visit()
    monkeypatch.setattr(api.network_participation, 'is_nmct_practice', lambda _: blocked != 'other_clinic')
    monkeypatch.setattr(cpt_policy, 'load_for_request', lambda _: None)
    review = {}
    if blocked == 'insurance':
        result['payment_mode'] = 'insurance'
    elif blocked == 'active_coverage':
        result['benefits']['active'] = True
    elif blocked == 'missing_history':
        source['recent_completed_appointments'] = []
    elif blocked == 'procedure':
        inputs['appointment_reason'] = 'EMG 4 areas'
    elif blocked == 'cleared_selection':
        review['selected_ids'] = []
    elif blocked == 'conflicting_price':
        schedule['rows'].append({'code': '99213', 'cash_cents': 17500, 'price_kind': 'per_unit'})
    elif blocked == 'other_service_issue':
        result['price_range']['service_issues'] = ['Unresolved procedure units']
    apply_nmct_cash_televisit(result, inputs, source, 'nmct', review, schedule)
    assert not result['price_range']['cash_complete']
    assert collection_guidance.build(result, review)['amount_cents'] is None


def test_previsit_cash_televisit_uses_shared_pricing(monkeypatch):
    result, inputs, source, schedule = visit()
    monkeypatch.setattr(api.network_participation, 'is_nmct_practice', lambda _: True)
    monkeypatch.setattr(cpt_policy, 'load_for_request', lambda _: None)
    apply_nmct_cash_televisit(result, inputs, source, 'nmct', {}, schedule)
    guidance = collection_guidance.build(result)
    assert guidance['amount_cents'] == 15000
    assert encounter_summary.build({**result, 'collection_guidance': guidance})['collect_today_cents'] == 15000
