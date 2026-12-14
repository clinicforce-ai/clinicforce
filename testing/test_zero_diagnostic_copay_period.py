"""A zero-dollar copay has the same value at every possible frequency."""

from app.insurance import visit_estimate


def _benefits(copay_cents: int, period: str = '') -> dict:
    return {
        'active': True,
        'coverage_level': 'individual',
        'network_status': 'in_network',
        'network_source': 'clinic_library_contract',
        'service_date_matches': True,
        'has_secondary': False,
        'requires_review': False,
        'review_reasons': [],
        'copay_cents': copay_cents,
        'copay_period': period,
        'coinsurance_percent': '0',
        'deductible_remaining_cents': 0,
        'deductible_applies': True,
        'oop_remaining_cents': 23075,
    }


def _priced_visit(copay_cents: int, *, nmct: bool = False, period: str = '',
                  first_allowed_cents: int = 10511) -> dict:
    benefits = _benefits(copay_cents, period)
    codes = [
        {'id': 'nerve', 'code': '95908', 'units': 1},
        {'id': 'muscle', 'code': '95886', 'units': 1},
    ]
    rates = [
        {'code': '95908', 'allowed_cents': first_allowed_cents, 'source_reference': 'synthetic-payer-contract'},
        {'code': '95886', 'allowed_cents': 8918, 'source_reference': 'synthetic-payer-contract'},
    ]
    return visit_estimate.price_lines(
        codes, rates, benefits, {'cost_share': 'payer_returned', 'nmct_visit_copay': nmct},
        service_date='2026-12-14'
    )


def test_zero_diagnostic_copay_needs_no_frequency_to_calculate_zero_share():
    result = _priced_visit(0)
    assert result['complete'] is True
    assert result['patient_min_cents'] == 0
    assert all(line['calculation']['patient_cents'] == 0 for line in result['lines'])
    assert all(not line['issues'] for line in result['lines'])


def test_positive_diagnostic_copay_still_needs_frequency_for_two_services():
    result = _priced_visit(2500)
    assert result['complete'] is False
    assert result.get('patient_min_cents') is None
    assert 'Confirm whether this copay applies once per visit or to each service.' in result['lines'][0]['issues']


def test_nmct_positive_diagnostic_copay_is_one_for_entire_visit_without_payer_period():
    result = _priced_visit(2500, nmct=True)
    assert result['complete'] is True
    assert result['patient_max_cents'] == 2500
    assert [line['calculation']['copay_cents'] for line in result['lines']] == [2500, 0]


def test_nmct_positive_diagnostic_copay_is_one_for_entire_visit_with_service_period():
    result = _priced_visit(2500, nmct=True, period='SERVICE')
    assert result['complete'] is True
    assert result['patient_max_cents'] == 2500
    assert [line['calculation']['copay_cents'] for line in result['lines']] == [2500, 0]


def test_nmct_visit_copay_spills_to_second_service_when_first_allowance_is_smaller():
    result = _priced_visit(2500, nmct=True, first_allowed_cents=1000)
    assert result['complete'] is True
    assert result['patient_max_cents'] == 2500
    assert [line['calculation']['patient_cents'] for line in result['lines']] == [1000, 1500]


def test_other_practices_keep_explicit_per_service_copay():
    result = _priced_visit(2500, period='SERVICE')
    assert result['complete'] is True
    assert result['patient_max_cents'] == 5000


def test_nmct_does_not_treat_unsupported_annual_period_as_a_visit_copay():
    result = _priced_visit(2500, nmct=True, period='CALENDAR_YEAR')
    assert result['complete'] is False
    assert 'The returned copay period needs a supported calculation rule.' in result['lines'][0]['issues']


def test_nmct_conflicting_positive_service_copays_require_review(monkeypatch):
    def selected_terms(_payload, _stc, _in_network, _secondary, *, procedure_code, **_kwargs):
        return _benefits(2500 if procedure_code == '95908' else 4000)

    monkeypatch.setattr(visit_estimate.commercial, 'normalize_stedi_271', selected_terms)
    codes = [{'id': 'nerve', 'code': '95908', 'units': 1},
             {'id': 'muscle', 'code': '95886', 'units': 1}]
    rates = [{'code': '95908', 'allowed_cents': 10511},
             {'code': '95886', 'allowed_cents': 8918}]
    result = visit_estimate.price_lines(codes, rates, _benefits(2500),
        {'cost_share': 'payer_returned', 'nmct_visit_copay': True}, payload={},
        service_date='2026-12-14')
    assert result['complete'] is False
    assert 'The selected services report different positive copays; confirm the one NMCT visit copay before pricing.' in result['lines'][1]['issues']
    assert 'The selected services report different positive copays; confirm the one NMCT visit copay before collection.' in result['service_issues']
