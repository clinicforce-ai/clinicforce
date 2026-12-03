"""The provisional biopsy fee scenario must never become a collection charge."""

from app.insurance import medicare_biopsy_reference


def _case():
    codes = ['99214', '11104', '11105', '11104', '11105']
    return {
        'payment_mode': 'insurance', 'service_date': '2026-10-27',
        'appointment_context': {'place_of_service': '11'},
        'identity': {'match_version': 2, 'status': 'matched', 'binding': 'synthetic'},
        'benefits': {'active': True, 'original_medicare': True,
                     'service_date_matches': True, 'deductible_remaining_cents': 0,
                     'coinsurance_percent': 20.0, 'has_secondary': True},
        'codes': [{'id': str(i), 'code': code, 'units': 1, 'modifiers': [],
                   'source': 'eCW scheduled service'} for i, code in enumerate(codes)],
        'price_range': {'mode': 'services', 'lines': [
            {'id': str(i), 'code': code, 'units': 1, 'modifiers': [], 'allowed_cents': None}
            for i, code in enumerate(codes)]},
        'selected_ids': [str(i) for i in range(5)],
    }


def test_october_four_lesion_medicare_reference():
    quote = medicare_biopsy_reference.quote(_case())
    assert quote['biopsy_allowed_cents'] == 30540
    assert quote['with_em_allowed_cents'] == 44281
    assert quote['biopsy_share_cents'] == 6108
    assert quote['with_em_share_cents'] == 8856
    assert quote['collectable'] is False


def test_biopsy_reference_requires_patient_bound_payer_and_matching_service():
    for change in (
        lambda case: case['identity'].update(status='review'),
        lambda case: case['benefits'].update(qmb_status='protected'),
        lambda case: case['benefits'].update(deductible_remaining_cents=None),
        lambda case: case['benefits'].update(coinsurance_percent=30),
        lambda case: case['appointment_context'].update(place_of_service='22'),
        lambda case: case['codes'][1].update(modifiers=['59']),
        lambda case: case['price_range']['lines'][4].update(code='11106'),
        lambda case: case.update(service_date='2026-09-30'),
    ):
        case = _case()
        change(case)
        assert medicare_biopsy_reference.quote(case) is None
