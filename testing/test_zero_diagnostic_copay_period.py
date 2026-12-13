"""A zero-dollar copay has the same value at every possible frequency."""

from app.insurance import visit_estimate


def _priced_visit(copay_cents: int) -> dict:
    benefits = {
        'active': True,
        'coverage_level': 'individual',
        'network_status': 'in_network',
        'network_source': 'clinic_library_contract',
        'service_date_matches': True,
        'has_secondary': False,
        'requires_review': False,
        'review_reasons': [],
        'copay_cents': copay_cents,
        'copay_period': '',
        'coinsurance_percent': '0',
        'deductible_remaining_cents': 0,
        'deductible_applies': True,
        'oop_remaining_cents': 23075,
    }
    codes = [
        {'id': 'nerve', 'code': '95908', 'units': 1},
        {'id': 'muscle', 'code': '95886', 'units': 1},
    ]
    rates = [
        {'code': '95908', 'allowed_cents': 10511, 'source_reference': 'synthetic-payer-contract'},
        {'code': '95886', 'allowed_cents': 8918, 'source_reference': 'synthetic-payer-contract'},
    ]
    return visit_estimate.price_lines(
        codes, rates, benefits, {'cost_share': 'payer_returned'}, service_date='2026-12-14'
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
