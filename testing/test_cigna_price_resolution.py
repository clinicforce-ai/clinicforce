"""A sparse Cigna televisit still exposes clinic prices and a specific next step."""

from unittest.mock import patch

from app.insurance.cigna_price_resolution import build
from app.api.routers import commercial_estimator as api


def _result():
    return {
        'payer': 'Cigna', 'payment_mode': 'insurance', 'service_date': '2026-12-16',
        'appointment_context': {'place_of_service': '10'},
        'codes': [{'code': '99213', 'units': 1, 'modifiers': []}],
        'benefits': {'active': True, 'network_status': 'unknown',
                     'copay_cents': None, 'coinsurance_percent': None},
        'collection_guidance': {'amount_cents': None},
        'price_range': {'mode': 'services', 'complete': False, 'lines': [
            {'code': '99213', 'allowed_cents': None}]},
    }


@patch('app.insurance.cigna_price_resolution.practice_prices.current')
@patch('app.insurance.cigna_price_resolution.commercial_store.cigna_clinic_rates')
def test_cigna_video_shows_cash_and_office_reference_without_collecting(clinic_rates, cash):
    clinic_rates.side_effect = lambda _p, _d, pos, _codes: (
        [{'code': '99213', 'allowed_cents': 8190}] if pos == '11' else [])
    cash.return_value = {'rows': [
        {'code': '99213', 'cash_cents': 15000, 'price_kind': 'per_unit'},
        {'code': '99213', 'cash_cents': 15000, 'price_kind': 'per_unit'},
    ]}
    result = _result()
    resolution = build(result, 'practice')
    assert resolution['cash_reference_cents'] == 15000
    assert resolution['office_reference_cents'] == 8190
    assert resolution['telehealth_rate_cents'] is None
    assert 'POS10_RATE_MISSING' in resolution['missing']
    assert 'VISIT_COST_SHARE_MISSING' in resolution['missing']
    assert resolution['contact']['phone'] == '800-882-4462'
    assert result['collection_guidance']['amount_cents'] is None


@patch('app.insurance.cigna_price_resolution.practice_prices.current')
@patch('app.insurance.cigna_price_resolution.commercial_store.cigna_clinic_rates')
def test_exact_video_rate_is_distinct_from_cash_and_office(clinic_rates, cash):
    clinic_rates.side_effect = lambda _p, _d, pos, _codes: (
        [{'code': '99213', 'allowed_cents': 7000}] if pos == '10' else
        [{'code': '99213', 'allowed_cents': 8190}])
    cash.return_value = None
    resolution = build(_result(), 'practice')
    assert resolution['telehealth_rate_cents'] == 7000
    assert 'POS10_RATE_MISSING' not in resolution['missing']
    assert 'VISIT_COST_SHARE_MISSING' in resolution['missing']


@patch('app.insurance.cigna_price_resolution.practice_prices.current', return_value=None)
@patch('app.insurance.cigna_price_resolution.commercial_store.cigna_clinic_rates', return_value=[])
def test_category_fee_is_visible_but_not_treated_as_pos10_contract(_rates, _cash):
    result = _result()
    result['price_range']['lines'][0].update(allowed_cents=8190,
                                            allowed_basis='payer_fee_schedule')
    resolution = build(result, 'practice')
    assert resolution['payer_category_fee_cents'] == 8190
    assert resolution['telehealth_rate_cents'] is None
    assert 'POS10_RATE_MISSING' in resolution['missing']


@patch('app.api.routers.commercial_flow.commercial_previsit_pricing._api.visit_estimate.price_lines')
@patch('app.api.routers.commercial_flow.commercial_previsit_pricing._api.commercial_store.matching_rates')
@patch('app.api.routers.commercial_flow.commercial_previsit_pricing._api._network_contract_evidence')
@patch('app.api.routers.commercial_flow.commercial_previsit_pricing._api._previsit_practice_path')
@patch('app.api.routers.commercial_flow.commercial_previsit_pricing._api._benefit_context')
@patch('app.api.routers.commercial_flow.commercial_previsit_pricing._api._office_service_types')
@patch('app.api.routers.commercial_flow.commercial_previsit_pricing._api.visit_estimate.is_telehealth')
@patch('app.api.routers.commercial_flow.commercial_previsit_pricing._api.visit_estimate.telehealth_pos_unresolved')
def test_exact_pos10_contract_rate_reaches_pricer(pos_unresolved, is_telehealth, office_types,
                                                  benefit_context, practice_path, contract,
                                                  matching_rates, price_lines):
    pos_unresolved.return_value = False
    is_telehealth.return_value = True
    office_types.return_value = ['98']
    benefit_context.return_value = {'provider_npi_conflict': False, 'place_of_service': '10'}
    practice_path.return_value = ({}, {'network_name': 'Video', 'place_of_service': '10'},
                                  {'rules': {}})
    contract.return_value = {'document_id': 'synthetic-contract'}
    matching_rates.return_value = [{'id': 'synthetic-rate', 'code': '99213',
                                   'modifier': '', 'allowed_cents': 7000}]
    price_lines.return_value = {'mode': 'services', 'lines': [], 'complete': True}
    api._previsit_range('practice', {'service_date': '2026-12-16', 'place_of_service': '10',
                                'telehealth_modality': 'audio_video'}, {'plan': 'Synthetic'},
                    'payer-id', [{'id': 'line', 'code': '99213', 'units': 1, 'modifiers': []}],
                    {'network_status': 'in_network'}, payer_name='Cigna')
    assert price_lines.call_args.args[1] == matching_rates.return_value
