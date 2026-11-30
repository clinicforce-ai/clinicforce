"""Clinic check-in decision when an insured visit has no supported advance."""
from __future__ import annotations

from app.insurance.collection import stedi_office_copay
from app.insurance.identity import patient_benefits_bound


def apply(result: dict, guidance: dict, review: dict | None = None) -> dict:
    guidance = stedi_office_copay.apply(result, guidance, review)
    if result.get('eligibility_request_state') in {'pending', 'indeterminate'}:
        return {**guidance, 'amount_cents': None, 'status': 'action_required',
                'basis': 'eligibility_pending',
                'reason': 'The payer eligibility check has not completed; the visit collection amount is pending.',
                'patient_message': 'The visit payment amount will be available after the payer check completes.'}
    identity = result.get('identity') or (result.get('benefits') or {}).get('identity') or {}
    unresolved_identity = identity.get('status') == 'review' and (
        identity.get('differences') or identity.get('policy_differences'))
    rechecked_without_advance = (identity.get('reconciliation_rule') == 'payer_name_recheck'
        and guidance.get('amount_cents') is None)
    if result.get('payment_mode') != 'cash' and (unresolved_identity or rechecked_without_advance):
        pending = {**guidance, 'amount_cents': None, 'status': 'action_required',
                   'basis': 'identity_recheck_required' if unresolved_identity else 'collection_review_required',
                   'reason': ('The payer and eCW member details differ. Reconcile the member and plan with the payer before setting a visit collection amount.'
                              if unresolved_identity else
                              'The payer-name recheck matched this member, but the visit collection requirements remain unresolved. Review the sourced office benefit and planned service before collecting.'),
                   'patient_message': 'The visit payment amount is pending a member-detail check.'}
        pending.pop('collection_rule', None)
        potential = stedi_office_copay.potential(result, review)
        if potential:
            pending['potential_office_collection'] = potential
        return pending
    amount = guidance.get('amount_cents')
    benefits = result.get('benefits') or {}
    coverage = benefits.get('coverage_evidence') or {}
    recovery = result.get('recovery') or {}
    visit_date = result.get('service_date')
    if (result.get('payment_mode') != 'cash' and amount is None and result.get('checked_at')
            and benefits.get('active') is False and coverage.get('status') == 'INACTIVE'
            and coverage.get('end') and visit_date and coverage['end'] < visit_date
            and patient_benefits_bound(identity) and not benefits.get('coverage_status_conflict')
            and not benefits.get('has_secondary')
            and not recovery.get('active_policy_count')
            and not any(candidate.get('active_medical') is True for candidate in recovery.get('candidates') or [])):
        pending = {**guidance, 'check_in_collection_cents': 0,
                   'check_in_decision': 'inactive_policy_hold',
                   'reason': f'The payer reports this policy inactive for the {visit_date} visit; its eligibility ended {coverage["end"]}. Collect $0 as an insured copay under this policy. Final patient responsibility is unknown.',
                   'patient_message': 'No insured copay is due under this inactive policy. A cash quote can be used if no replacement coverage applies.'}
        price = result.get('price_range') or {}
        cash_amount = price.get('cash_min_cents')
        if (price.get('cash_complete') and not price.get('service_issues')
                and type(cash_amount) is int and cash_amount >= 0
                and cash_amount == price.get('cash_max_cents')):
            payments = (review or {}).get('payments') or {}
            paid = payments.get('amount_cents', 0) if payments.get('reference') else 0
            pending['self_pay_recommendation'] = {'amount_cents': max(0, cash_amount - paid),
                'source': 'practice_cash_schedule'}
            pending['check_in_decision'] = 'inactive_policy_self_pay_recommended'
            pending['reason'] += f' The clinic cash quote is ${cash_amount / 100:.2f} for the planned services; select Cash if no replacement coverage applies.'
            if ((review or {}).get('payment_mode') is None
                    and recovery.get('state') == 'complete' and recovery.get('exhausted') is True
                    and recovery.get('outcome') in {'no_match', 'review_needed'}
                    and recovery.get('active_policy_count') == 0
                    and type(recovery.get('raw_candidate_count')) is int
                    and not benefits.get('source_errors')
                    and sum(row.get('status') == 'active' for row in result.get('coverage_records') or []) <= 1
                    and (result.get('card_check') or {}).get('status') not in {'conflict', 'multiple_cards'}):
                from app.insurance import collection_guidance
                result['payment_mode'] = 'cash'
                result['cash_fallback'] = {'reason': 'the matched policy is inactive for this visit and no active replacement was found; confirm other coverage before charging'}
                return collection_guidance.build(result, review)
        return pending
    if result.get('nmct_fixed_office_copay_advance_enabled') is not True:
        return guidance
    if type(amount) is int and 0 <= amount <= 100_000_000:
        if amount == 0:
            potential = stedi_office_copay.potential(result, review)
            if potential:
                return {**guidance, 'potential_office_collection': potential}
        return guidance
    pending = {**guidance}
    if amount is not None:
        pending.update(amount_cents=None, status='action_required', basis='invalid_collection_amount',
                       reason='The visit collection amount is invalid. Recalculate the estimate before collecting.',
                       patient_message='The visit payment amount is pending a corrected estimate.')
        pending.pop('collection_rule', None)
    potential = stedi_office_copay.potential(result, review)
    if potential:
        pending['potential_office_collection'] = potential
    return pending
