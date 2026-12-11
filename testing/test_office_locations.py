"""Exact clinic office mapping before an insured Medicare price is shown."""
from copy import deepcopy

from app.api.routers import commercial_estimator as api  # noqa: F401
from app.api.routers.commercial_flow.commercial_practice import _ecw_practice_config
from app.api.routers.commercial_flow.commercial_previsit_medicare import apply_part_b_met_deductible
from app.insurance import commercial_store, office_locations


def _case(location='ecw-location'):
    return {'previsit_context': {
        'inputs': {'service_date': '2026-12-11', 'place_of_service': None},
        'source': {'location_id': location},
        'result': {'benefits': {'original_medicare': True},
                   'appointment_context': {'place_of_service': None}}}}


def test_saved_medicare_exact_office_mapping_reprices_without_changing_saved_case(monkeypatch):
    monkeypatch.setattr(office_locations, 'active', lambda practice, day: {
        'ecw-location': {'ecw_location_id': 'ecw-location', 'status': 'active'}}
        if day >= '2026-12-11' else {})
    monkeypatch.setattr(commercial_store, 'list_networks', lambda practice: [])
    saved = _case()
    projected = office_locations.apply_saved_office(saved, 'synthetic-clinic')
    assert projected is not saved
    assert projected['previsit_context']['inputs']['place_of_service'] == '11'
    assert projected['previsit_context']['result']['appointment_context']['place_of_service'] == '11'
    assert saved['previsit_context']['inputs']['place_of_service'] is None
    assert office_locations.apply_saved_office(_case('different-location'), 'synthetic-clinic') == _case('different-location')
    earlier = deepcopy(saved)
    earlier['previsit_context']['inputs']['service_date'] = '2026-12-10'
    assert office_locations.apply_saved_office(earlier, 'synthetic-clinic') is earlier


def test_saved_commercial_exact_office_mapping_reprices_without_changing_saved_case(monkeypatch):
    monkeypatch.setattr(office_locations, 'active', lambda practice, day: {
        'ecw-location': {'ecw_location_id': 'ecw-location', 'status': 'active'}})
    monkeypatch.setattr(commercial_store, 'list_networks', lambda practice: [])
    saved = _case()
    saved['previsit_context']['result']['benefits'] = {'active': True, 'original_medicare': False}
    projected = office_locations.apply_saved_office(saved, 'synthetic-clinic')
    assert projected is not saved
    assert projected['previsit_context']['inputs']['place_of_service'] == '11'
    assert projected['previsit_context']['result']['appointment_context']['place_of_service'] == '11'
    assert saved['previsit_context']['inputs']['place_of_service'] is None
    saved['previsit_context']['inputs']['place_of_service'] = '22'
    assert office_locations.apply_saved_office(saved, 'synthetic-clinic') is saved
    saved['previsit_context']['inputs']['place_of_service'] = None
    saved['previsit_context']['result']['appointment_context']['place_of_service'] = '22'
    assert office_locations.apply_saved_office(saved, 'synthetic-clinic') is saved
    saved['previsit_context']['result']['appointment_context']['place_of_service'] = None
    saved['previsit_context']['result']['payment_mode'] = 'cash'
    assert office_locations.apply_saved_office(saved, 'synthetic-clinic') is saved


def test_conflicting_verified_location_setting_does_not_apply(monkeypatch):
    monkeypatch.setattr(office_locations, 'active', lambda practice, day: {
        'ecw-location': {'ecw_location_id': 'ecw-location', 'status': 'active'}})
    monkeypatch.setattr(commercial_store, 'list_networks', lambda practice: [
        {'location_id': 'ecw-location', 'place_of_service': '22', 'status': 'verified',
         'effective_from': '2026-01-01', 'effective_to': None}])
    saved = _case()
    assert office_locations.apply_saved_office(saved, 'synthetic-clinic') is saved


def test_current_exact_office_mapping_feeds_ecw_reader(monkeypatch):
    monkeypatch.setattr(commercial_store, 'list_connections', lambda practice: [])
    monkeypatch.setattr(commercial_store, 'list_networks', lambda practice: [])
    monkeypatch.setattr(office_locations, 'active', lambda practice, day: {
        'ecw-location': {'ecw_location_id': 'ecw-location', 'status': 'active'}})
    monkeypatch.setattr(office_locations, 'mapped', lambda practice, location, day: {'status': 'active'})
    config = _ecw_practice_config('synthetic-clinic')
    assert config['locations']['ecw-location']['place_of_service'] == '11'


def test_original_medicare_does_not_require_nonexistent_annual_oop_limit():
    benefits = {'original_medicare': True, 'review_reasons': [
        'Confirm the remaining individual out-of-pocket maximum.'], 'requires_review': True}
    apply_part_b_met_deductible({}, '2026-12-11', benefits)
    assert benefits['review_reasons'] == []
    assert benefits['requires_review'] is False
