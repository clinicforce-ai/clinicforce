"""Guard the NMCT UMR administered Choice Plus pricing alias."""
from __future__ import annotations

from app.api.routers import commercial_estimator as _api
from app.insurance import network_product_roster


def _verified_umr_choice_plus(result: dict, benefits: dict, practice_id: str, inputs: dict,
                              source: dict, payload: dict | None) -> bool:
    """Bind a UMR administered Choice Plus card to NMCT's UHC network evidence."""
    card = result.get('card_check') or {}
    scope = source.get('payer_plan_scope') or {}
    identity = benefits.get('identity') or result.get('identity') or {}
    payer_group = str(scope.get('group_number') or '')
    network_names = {network_product_roster.product_key(name)
                     for name in source.get('payer_network_names') or []}
    rendering = str((inputs.get('rendering_provider') or {}).get('npi') or '')
    clinic_rendering = str((source.get('rendering_provider') or {}).get('npi') or '')
    returned = str(((payload or {}).get('provider') or {}).get('npi') or '')
    billing = str((source.get('billing_provider') or {}).get('npi') or '')
    return bool(_api.network_participation.is_nmct_practice(practice_id)
        and str(result.get('payer') or '').strip().casefold() == 'umr'
        and str((payload or {}).get('payerId') or '') == '39026'
        and card.get('status') == 'payer_verified'
        and card.get('umr_choice_plus_candidate') is True
        and card.get('resolved_conflicts') == ['group_number']
        and benefits.get('active') is True and benefits.get('service_date_matches') is not False
        and not benefits.get('has_secondary') and not benefits.get('network_conflict')
        and not benefits.get('source_errors') and not benefits.get('historical_only')
        and not _api.network_participation.verified_out_of_network(benefits)
        and _api.insurance_identity.patient_benefits_bound(identity)
        and source.get('payer_plan_bound') is True
        and network_names == {'unitedhealthcarechoiceplus'}
        and payer_group
        and str(inputs.get('place_of_service') or '') == '11'
        and source.get('location_id') and rendering and rendering == clinic_rendering
        and (not returned or returned in {rendering, billing})
        and _api.commercial_store.matching_network_product(practice_id, 'uhc', 'choiceplus',
                                                            str(inputs.get('service_date') or '')))
