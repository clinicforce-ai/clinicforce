"""Check-in copay from one verified commercial policy when other coverage exists."""
from __future__ import annotations

import re

from app.insurance import commercial, insurance_product
from app.insurance.choice_plus_emg_proxy import unconfirmed_date_fee_reference
from app.insurance.collection import stedi_office_copay
from app.insurance.identity import patient_plan_applies
from app.insurance.network_participation import verified_in_network


_ALLOWED_COPAY_NOTES = {'other_coverage', 'office_deductible_unresolved',
                        'office_coinsurance_unresolved', 'oop_remaining_unknown',
                        'other_service_unpriced', 'other_service_excluded'}


def _multiple(result: dict) -> bool:
    benefits = result.get('benefits') or {}
    return (benefits.get('has_secondary') is True or
            (result.get('recovery') or {}).get('reason_code') == 'multiple_active_policies')


def _medicare_blocks_advance(result: dict) -> bool:
    benefits = result.get('benefits') or {}
    if (benefits.get('original_medicare') or benefits.get('medicare_part_b_secondary')
            or benefits.get('qmb_status') == 'protected'
            or (result.get('billing_protection') or {}).get('status') == 'qmb'):
        return True
    selected_names = (((result.get('plan_details') or {}).get('stedi') or {}).get('names') or
                      (benefits.get('plan_details') or {}).get('names') or [])
    other_names = [name for row in result.get('coverage_records') or []
                   for name in row.get('payer') or []]
    order = benefits.get('primary_secondary_order') or {}
    other_names.append(order.get('secondary_payer'))
    medicare_present = any(insurance_product.is_medicare_advantage([str(name or '')]) or
                           re.search(r'\bmedicare\b', str(name or ''), re.I)
                           for name in [result.get('payer'), *selected_names, *other_names])
    if not medicare_present:
        return False
    protection = result.get('billing_protection') or {}
    identity = result.get('identity') or benefits.get('identity') or {}
    selected_primary_ma = (insurance_product.is_medicare_advantage(selected_names)
        and order.get('status') == 'verified'
        and order.get('primary_payer_id') == (result.get('stedi_payer') or {}).get('id')
        and protection.get('status') == 'not_qmb' and protection.get('reference')
        and protection.get('verified_at')
        and protection.get('identity_binding') == identity.get('binding'))
    return not selected_primary_ma


def _card_matches(result: dict) -> bool:
    card = result.get('card_check') or {}
    status = card.get('status') or 'not_found'
    return (status in {'not_found', 'unavailable', 'payer_verified'} or
            status in {'matched', 'filled_missing'} and card.get('payer_response_match') is True)


def quote(result: dict, review: dict | None = None) -> dict | None:
    """Price only one sourced office copay; never infer a deductible or coinsurance."""
    benefits = result.get('benefits') or {}
    identity = result.get('identity') or benefits.get('identity') or {}
    policy = result.get('collection_policy') or {}
    if (not _multiple(result) or result.get('payment_mode') != 'insurance'
            or not result.get('checked_at') or not _card_matches(result)
            or not patient_plan_applies(benefits, identity, str(result.get('service_date') or ''))
            or benefits.get('historical_only') or benefits.get('source_errors')
            or benefits.get('network_conflict') or _medicare_blocks_advance(result)
            or result.get('refresh_requires_selection') is True
            or not all(policy.get(key) for key in ('approved_by', 'approved_at', 'reference'))
            or policy.get('mode') not in {'collect_verified_copay', 'collect_supported_advance'}):
        return None
    potential = stedi_office_copay.potential(result, review)
    if (not potential or any(issue.get('code') not in _ALLOWED_COPAY_NOTES
                             for issue in potential.get('issues') or [])):
        return None
    amount = potential.get('amount_cents')
    copay = potential.get('copay_cents')
    if (type(amount) is not int or not 0 < amount <= 100_000
            or type(copay) is not int or amount > copay):
        return None
    return {'amount_cents': amount, 'copay_cents': copay,
            'office_code': potential['office_code']}


def apply(result: dict, guidance: dict, review: dict | None = None) -> dict:
    """Use the sourced copay or make a $0 claim-first check-in decision."""
    benefits = result.get('benefits') or {}
    identity = result.get('identity') or benefits.get('identity') or {}
    if (not _multiple(result) or result.get('payment_mode') != 'insurance'
            or guidance.get('amount_cents') is not None or not result.get('checked_at')
            or benefits.get('historical_only') or benefits.get('source_errors')):
        return guidance
    visit_bound = patient_plan_applies(benefits, identity, str(result.get('service_date') or ''))
    if not visit_bound and not (
            result.get('nmct_fixed_office_copay_advance_enabled') is True
            and result.get('eligibility_request_state') in {None, 'complete'}
            and result.get('service_date') and not result.get('eligibility_failure')
            and result.get('refresh_requires_selection') is not True
            and (result.get('card_check') or {}).get('status') not in {'conflict', 'multiple_cards'}
            and (result.get('recovery') or {}).get('reason_code') != 'same_policy_evidence_conflict'
            and commercial.is_united_healthcare_payer(result) and verified_in_network(benefits)
            and unconfirmed_date_fee_reference(benefits, (result.get('price_range') or {}).get('lines') or [],
                                               (result.get('appointment_context') or {}).get('place_of_service'))):
        return guidance
    selected = quote(result, review)
    common = {**guidance, 'unresolved_collection_reason': guidance.get('reason')}
    for key in ('policy_setup_required', 'positive_advance_policy_missing'):
        common.pop(key, None)
    if selected:
        return {**common, 'amount_cents': selected['amount_cents'], 'status': 'estimated',
            'basis': 'payer_reported_copay',
            'payer_reported_office_copay_cents': selected['copay_cents'],
            'office_visit_copay_advance': {'amount_cents': selected['amount_cents'],
                'source': 'selected_payer_271'},
            'collection_rule': {'mode': 'multiple_policy_payer_copay',
                'reference': (result['collection_policy'] or {})['reference']},
            'reason': ('Collect the selected payer’s reported office copay as a provisional advance, '
                       'less verified payments. Reconcile all claims and refund any excess.'),
            'patient_message': ('The clinic requests the selected payer’s office copay now. '
                                'Other coverage may reduce the final patient balance.')}
    return {**common, 'amount_cents': 0, 'status': 'zero_advance',
        'basis': 'claim_after_service',
        'collection_rule': {'mode': 'multiple_policy_no_copay',
            'reference': 'Multiple-policy copay-only check-in decision'},
        'reason': ('Collect $0 at check-in while staff verify the visit-date benefits and reconcile the reported '
                   'other coverage. Determine any later patient balance after the applicable claims are processed.'
                   if not visit_bound else
                   'Collect $0 at check-in because no applicable copay can be collected from the selected '
                   'payer response. Submit the claims and determine any later patient balance from their remittances.'),
        'patient_message': 'No payment is requested at check-in. Final responsibility follows the processed claims.'}
