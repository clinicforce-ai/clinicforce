"""A next-month BCBSTX rejection is a check-in hold, not a coverage verdict."""

from copy import deepcopy
from datetime import date

from app.insurance import arrival_zero_default, collection_guidance, encounter_summary, amount_explanation
from testing.synthetic_policy import ADVANCE_POLICY


def saved_next_month_visit():
    return {
        'payer': 'Blue Cross Blue Shield Tx',
        'payment_mode': 'insurance',
        'service_date': '2026-12-01',
        'eligibility_request_state': 'rejected',
        'eligibility_failure': {'kind': 'eligibility_rejected', 'codes': ['62'],
                                'attempted_at': '2026-11-30T04:34:17Z'},
        'ecw_coverage_active': True,
        'nmct_fixed_office_copay_advance_enabled': True,
        'collection_policy': ADVANCE_POLICY,
        'appointment_context': {'place_of_service': '11'},
        'card_check': {'status': 'not_found', 'conflicts': []},
        'identity': {'status': 'review', 'differences': [], 'policy_differences': []},
        'benefits': {'active': None, 'has_secondary': False, 'network_status': 'unknown'},
        'codes': [{'id': 'office', 'code': '99214', 'units': 1}],
        'price_range': {'mode': 'services', 'complete': False, 'lines': [
            {'id': 'office', 'code': '99214', 'units': 1, 'modifiers': [],
             'allowed_cents': None, 'calculation': None,
             'benefits': {'active': None}}]},
    }


def test_next_month_rejected_office_visit_collects_zero_only_until_month_opens(monkeypatch):
    monkeypatch.setattr(arrival_zero_default, '_clinic_today', lambda: date(2026, 11, 29), raising=False)
    result = saved_next_month_visit()
    guidance = arrival_zero_default.apply(result, collection_guidance.build(result))
    assert guidance['amount_cents'] == 0
    assert guidance['basis'] == 'claim_after_service'
    assert guidance['collection_rule']['mode'] == 'clinic_zero_arrival_default'
    assert 'December' in guidance['reason']
    assert 'not confirm' in guidance['reason'].lower()
    summary = encounter_summary.build({**result, 'collection_guidance': guidance})
    assert summary['collect_today_cents'] == 0
    assert summary['estimated_total_patient_min_cents'] is None
    assert amount_explanation.build(result, guidance)['reason_code'] == 'collection_deferred'

    monkeypatch.setattr(arrival_zero_default, '_clinic_today', lambda: date(2026, 12, 1))
    later = arrival_zero_default.apply(result, collection_guidance.build(result))
    assert later['amount_cents'] is None
    assert amount_explanation.build(result, later)['reason_code'] == 'payer_date_outside_window'


def test_date_window_hold_does_not_hide_other_rejections_or_services(monkeypatch):
    monkeypatch.setattr(arrival_zero_default, '_clinic_today', lambda: date(2026, 11, 29), raising=False)
    for change in (
        lambda r: r['eligibility_failure'].update(codes=['72']),
        lambda r: r.update(ecw_coverage_active=False),
        lambda r: r['benefits'].update(active=False),
        lambda r: r['price_range']['lines'].append({'code': '95911', 'units': 1}),
        lambda r: r['card_check'].update(status='conflict'),
        lambda r: r.update(payer='Aetna'),
    ):
        result = deepcopy(saved_next_month_visit())
        change(result)
        assert arrival_zero_default.apply(result, collection_guidance.build(result))['amount_cents'] is None
