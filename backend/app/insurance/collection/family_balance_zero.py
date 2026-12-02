"""Bounded zero check-in decision from same-plan family benefit evidence."""

from app.insurance.network_participation import verified_in_network
from app.insurance.identity import patient_benefits_bound
from app.insurance.benefit_review import selected_service_blocker


def apply_family_balance_zero_deferral(result: dict, guidance: dict, *,
                                       source_errors: list, adverse: bool,
                                       same_policy_conflict: bool,
                                       unresolved_order: bool, ma_plan: bool) -> None:
    """Set a zero check-in advance for a sourced, met-family-deductible office visit."""
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    identity = result.get('identity') or benefits.get('identity') or {}
    card = result.get('card_check') or {}
    proposed_ids = [code.get('id') for code in result.get('codes') or []]
    suggested_ids = (result.get('service_plan') or {}).get('recommended_ids') or []
    suggested_plan = (bool(suggested_ids) and len(set(suggested_ids)) == len(suggested_ids)
                      and set(suggested_ids) == set(proposed_ids)
                      == {line.get('id') for line in lines})
    if (guidance.get('amount_cents') is not None or result.get('payment_mode') == 'cash'
            or source_errors or adverse or same_policy_conflict or unresolved_order
            or ma_plan or benefits.get('original_medicare')
            or result.get('refresh_requires_selection') is True
            or benefits.get('active') is not True or benefits.get('service_date_matches') is False
            or benefits.get('has_secondary') or benefits.get('network_conflict')
            or benefits.get('coverage_status_conflict') or benefits.get('coverage_dates_invalid')
            or benefits.get('historical_only') or benefits.get('separate_copay_limit')
            or not patient_benefits_bound(identity) or not verified_in_network(benefits)
            or card.get('status') in {'conflict', 'mismatch', 'multiple_cards'}
            or card.get('independent_ecw_check') is True or card.get('conflicts')
            or price.get('mode') != 'services' or price.get('service_issues')
            or result.get('service_selection_status') == 'preview' and not suggested_plan
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or len(lines) != 1 or selected_service_blocker(benefits.get('network_status') or 'unknown', identity, lines)):
        return
    line = lines[0]
    terms = line.get('benefits') or {}
    allowed_issues = {
        'Confirm whether authorization applies to this service and, if required, that it is approved.',
        "Confirm the plan's referral requirement and, if required, that a referral is on file.",
        "Review the payer's benefit limits before estimating patient cost.",
    }
    def only_unresolved_requirements(issue: str) -> bool:
        remaining = str(issue).strip()
        for phrase in allowed_issues:
            remaining = remaining.replace(phrase, '').strip()
        return not remaining

    if (not str(line.get('code') or '').isdigit()
            or not (99202 <= int(line['code']) <= 99205 or 99212 <= int(line['code']) <= 99215)
            or line.get('units') != 1 or line.get('modifiers')
            or any(not only_unresolved_requirements(issue) for issue in line.get('issues') or [])
            or type(line.get('allowed_cents')) is not int or line['allowed_cents'] <= 0
            or (line.get('rate_resolution') or {}).get('status') != 'RESOLVED'
            or terms.get('active') is not True or terms.get('network_status') != 'in_network'
            or terms.get('coverage_status_conflict') or terms.get('separate_copay_limit')
            or terms.get('deductible_balance_scope') != 'family_fallback'
            or terms.get('deductible_remaining_cents') != 0 or not terms.get('deductible_id')
            or terms.get('oop_balance_scope') != 'family_fallback'
            or type(terms.get('oop_remaining_cents')) is not int or not terms.get('oop_id')
            or terms.get('copay_cents') != 0 or not terms.get('copay_id')
            or str(terms.get('coinsurance_percent')) not in {'0', '0.0', '0.00'}
            or not terms.get('coinsurance_id')):
        return
    guidance.update(amount_cents=0, status='zero_advance', basis='claim_after_service',
        reason=(f'Collect $0 at check-in for the proposed CPT {line["code"]} office visit. '
                'The selected payer benefit reports a $0 copay and 0% coinsurance, and the '
                '$0 remaining family in-network deductible is used where an individual balance was not returned. '
                'Confirm unresolved referral, authorization and benefit-limit conditions before service. '
                'The processed claim determines final responsibility.'),
        patient_message='No payment is requested at arrival. Final responsibility follows the processed insurance claim.',
        collection_rule={'mode': 'family_balance_zero_cost_share_deferral',
                         'reference': 'Selected office benefit and same-plan family in-network balances'})
    guidance.pop('policy_setup_required', None)
