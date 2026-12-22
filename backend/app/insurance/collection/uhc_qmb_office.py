"""Zero arrival collection for verified UHC Medicare office scenarios."""

from app.insurance.identity import patient_benefits_bound
from app.insurance import commercial, insurance_product
from app.insurance.network_participation import verified_in_network
from app.insurance.published_plan_benefits import UHC_TX_QMB_H4514_024_2026, UHC_TX_QMB_OFFICE_CODES


def apply(result: dict, guidance: dict, amount: int | None, unresolved_order: bool,
          same_policy_conflict: bool, line_blocker: object, source_errors: list, *,
          qmb_unresolved: bool = False, adverse: bool = False) -> int | None:
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    line = lines[0] if len(lines) == 1 else {}
    code = line.get('code')
    pos = (result.get('appointment_context') or {}).get('place_of_service')
    identity = result.get('identity') or benefits.get('identity') or {}
    matched_office = (
        benefits.get('published_plan_rule') == UHC_TX_QMB_H4514_024_2026
        and benefits.get('active') is True and benefits.get('service_date_matches') is not False
        and patient_benefits_bound(identity)
        and not benefits.get('has_secondary') and not unresolved_order
        and not same_policy_conflict and not benefits.get('network_conflict')
        and not benefits.get('coverage_status_conflict')
        and not benefits.get('coverage_dates_invalid')
        and not benefits.get('historical_only') and not source_errors
        and not line_blocker and not price.get('service_issues')
        and result.get('refresh_requires_selection') is not True
        and price.get('mode') == 'services'
        and (not result.get('selected_ids') or result['selected_ids'] == [line.get('id')])
        and code in UHC_TX_QMB_OFFICE_CODES and line.get('units') == 1
        and (code == '99213' or (pos == '11' and not line.get('modifiers')))
        and (line.get('benefits') or {}).get('active') is True
        and (line.get('benefits') or {}).get('copay_cents') == 0
    )
    if matched_office:
        guidance.update(status='zero_advance', basis='published_uhc_tx_qmb_office',
            reason=f'The matched 2026 UHC Dual Complete QMB plan publishes a $0 specialist office visit. QMB billing protection prohibits collecting Medicare cost sharing for covered care. Collect $0 for the proposed CPT {code} visit. Confirm the referral, provider participation and final billed services.')
        return 0
    card = result.get('card_check') or {}
    selected = lines[0] if len(lines) == 1 else {}
    terms = selected.get('benefits') or {}
    code = str(selected.get('code') or '')
    plan = (result.get('plan_details') or {}).get('stedi') or benefits.get('plan_details') or {}
    booked_ma = (result.get('appointment_id') and result.get('eligibility_request_state') == 'complete'
                 and commercial.is_united_healthcare_payer(result)
                 and insurance_product.is_medicare_advantage(plan.get('names'))
                 and verified_in_network(benefits) and card.get('status') not in {'conflict', 'mismatch', 'multiple_cards'}
                 and not card.get('conflicts') and not card.get('independent_ecw_check')
                 and not result.get('eligibility_failure') and terms.get('copay_id'))
    if (amount is None and qmb_unresolved and not adverse
            and result.get('nmct_fixed_office_copay_advance_enabled') is True
            and result.get('payment_mode') == 'insurance'
            and (card.get('uhc_medicare_ecw_response_match') is True or booked_ma)
            and card.get('status') != 'conflict' and patient_benefits_bound(identity)
            and benefits.get('active') is True and benefits.get('service_date_matches') is not False
            and not benefits.get('coverage_status_conflict') and not benefits.get('coverage_dates_invalid')
            and not benefits.get('historical_only') and not benefits.get('has_secondary')
            and not benefits.get('network_conflict') and not unresolved_order and not same_policy_conflict
            and not line_blocker and not source_errors and not price.get('service_issues')
            and result.get('refresh_requires_selection') is not True
            and (result.get('appointment_context') or {}).get('place_of_service') == '11'
            and price.get('mode') == 'services'
            and (not result.get('selected_ids') or result['selected_ids'] == [selected.get('id')])
            and code.isdecimal() and 99212 <= int(code) <= 99215
            and selected.get('units') == 1 and not selected.get('modifiers')
            and terms.get('active') is True and type(terms.get('copay_cents')) is int
            and (terms['copay_cents'] > 0 or booked_ma and terms['copay_cents'] == 0
                 and terms.get('deductible_applies') is False and str(terms.get('coinsurance_percent')) in {'0', '0.0', '0.00'})):
        guidance.update(status='zero_advance', basis='claim_after_service',
            reason='Collect $0 upfront while Medicare QMB protection is unverified. Keep the reported UHC specialist copay visible and reconcile the patient balance after the claim.',
            collection_rule={'mode': 'clinic_zero_arrival_default',
                             'reference': 'NMCT UHC Medicare Advantage office check-in hold for unverified QMB status'})
        return 0
    return amount
