"""Clinic check-in decision when an insured visit has no supported advance."""
from __future__ import annotations
from calendar import month_name
from datetime import date, datetime
from zoneinfo import ZoneInfo
import re

from app.insurance.collection import aetna_hsa_office, medicare_identity_hold, multiple_policy_copay, stedi_office_copay
from app.insurance.collection.requirements import requirement_blocker
from app.insurance.network_participation import verified_in_network
from app.insurance import aetna_fees, cpt_rules, insurance_product
from app.insurance.identity import patient_benefits_bound


def _clinic_today():
    return datetime.now(ZoneInfo('America/New_York')).date()


def apply(result: dict, guidance: dict, review: dict | None = None) -> dict:
    guidance = stedi_office_copay.apply(result, guidance, review)
    guidance = medicare_identity_hold.apply(result, guidance)
    guidance = aetna_hsa_office.apply(result, guidance, review)
    if guidance.get('basis') == aetna_hsa_office.BASIS or (guidance.get('collection_rule') or {}).get('reference') == 'Aetna HSA earlier-date office coinsurance deferral':
        return guidance
    if (guidance.get('collection_rule') or {}).get('reference') == medicare_identity_hold.REFERENCE:
        return guidance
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
    guidance = multiple_policy_copay.apply(result, guidance, review)
    amount = guidance.get('amount_cents')
    benefits = result.get('benefits') or {}
    coverage = benefits.get('coverage_evidence') or {}
    recovery = result.get('recovery') or {}
    visit_date = result.get('service_date')
    if (result.get('payment_mode') != 'cash' and amount is None and result.get('checked_at')
            and benefits.get('active') is False and (coverage.get('status') == 'INACTIVE'
                or coverage.get('status') == 'EXPIRED' and recovery.get('reason_code') == 'expired_policy')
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
            if (not result.get('scheduled_coverage') and (review or {}).get('payment_mode') is None
                    and recovery.get('state') == 'complete' and recovery.get('exhausted') is True
                    and recovery.get('outcome') in {'no_match', 'review_needed', 'inactive'}
                    and recovery.get('active_policy_count') == 0
                    and type(recovery.get('raw_candidate_count')) is int
                    and not benefits.get('source_errors')
                    and sum(row.get('status') == 'active' for row in result.get('coverage_records') or []) <= 1
                    and (result.get('card_check') or {}).get('status') not in {'conflict', 'multiple_cards'}):
                from app.insurance import collection_guidance
                result['payment_mode'] = 'cash'
                result['cash_fallback'] = {'reason': 'the matched policy is inactive for this visit and no active replacement was found; confirm other coverage before charging'}
                if recovery.get('reason_code') == 'expired_policy':
                    result['cash_fallback'] = {'kind': 'expired_policy', 'reason': recovery['message'] +
                        ' Confirm current coverage and the performed service before charging.'}
                return collection_guidance.build(result, review)
        return pending
    failure = result.get('eligibility_failure') or {}
    lines = (result.get('price_range') or {}).get('lines') or []
    visit_date = str(result.get('service_date') or '')
    try:
        visit_day = date.fromisoformat(visit_date)
    except ValueError:
        visit_day = None
    if (result.get('payment_mode') == 'insurance' and amount is None
            and result.get('nmct_fixed_office_copay_advance_enabled') is True
            and (result.get('collection_policy') or {}).get('mode') == 'collect_supported_advance'
            and re.fullmatch(r'(?:blue cross (?:and )?blue shield (?:of )?(?:tx|texas)|bcbstx)',
                             str(result.get('payer') or '').strip(), re.I)
            and result.get('ecw_coverage_active') is True
            and result.get('eligibility_request_state') == 'rejected'
            and failure.get('kind') == 'eligibility_rejected' and failure.get('codes') == ['62']
            and failure.get('attempted_at') and visit_day is not None
            and visit_day.strftime('%Y-%m') > _clinic_today().strftime('%Y-%m')
            and (result.get('appointment_context') or {}).get('place_of_service') == '11'
            and benefits.get('active') is not False and not benefits.get('has_secondary')
            and (benefits.get('coverage_evidence') or {}).get('status') not in
                {'INACTIVE', 'EXPIRED', 'CONFLICT'}
            and not benefits.get('coverage_status_conflict') and not benefits.get('source_errors')
            and (result.get('card_check') or {}).get('status') not in {'conflict', 'multiple_cards'}
            and not (result.get('recovery') or {}).get('active_policy_count')
            and len(lines) == 1 and lines[0].get('code') in
                {str(n) for n in (*range(99202, 99206), *range(99212, 99216))}
            and lines[0].get('units') == 1 and not lines[0].get('modifiers')):
        visit_month = month_name[visit_day.month]
        next_step = ('The two-day recheck falls outside the payer window. Staff must review coverage directly with the payer'
                     if visit_day.day <= 2 else
                     'Review the specialist office benefit after the eligibility check two days before the visit')
        return {**guidance, 'amount_cents': 0, 'status': 'zero_advance',
                'basis': 'claim_after_service',
                'collection_rule': {'mode': 'clinic_zero_arrival_default',
                    'reference': 'BCBSTX 270/271 current-month date window; NMCT no-upfront check-in hold'},
                'reason': (f'Collect $0 at check-in for this proposed office visit while the payer date window is closed. '
                           f'BCBSTX rejected the {visit_month} eligibility inquiry with code 62; this does not confirm '
                           f'coverage, network participation or a $0 patient share. {next_step}, then update the '
                           'collection amount before the visit. Final responsibility follows the processed claim.'),
                'patient_message': (f'No payment is requested yet. The payer could not check {visit_month} coverage '
                                    'before that month. The clinic will review your coverage.')}
    if result.get('nmct_fixed_office_copay_advance_enabled') is not True:
        return guidance
    if type(amount) is int and 0 <= amount <= 100_000_000:
        if amount == 0:
            potential = stedi_office_copay.potential(result, review)
            if potential:
                return {**guidance, 'potential_office_collection': potential}
        return guidance
    price = result.get('price_range') or {}
    card = result.get('card_check') or {}
    # CPT selection controls claim pricing, but an uncoded booked visit can still
    # have a check-in decision. Defer the advance when no supported service exists.
    if (amount is None and result.get('payment_mode') == 'insurance'
            and guidance.get('basis') == 'missing_collection_inputs'
            and result.get('appointment_id') and result.get('checked_at')
            and result.get('eligibility_request_state') == 'complete'
            and visit_day is not None and not result.get('eligibility_failure')
            and not result.get('codes') and not result.get('selected_ids') and not lines
            and not price.get('service_issues') and not result.get('refresh_requires_selection')
            and benefits.get('active') is True and benefits.get('service_date_matches') is not False
            and coverage.get('status') not in {'INACTIVE', 'EXPIRED', 'FUTURE', 'CONFLICT'}
            and (not coverage.get('start') or coverage['start'] <= visit_date)
            and (not coverage.get('end') or coverage['end'] >= visit_date)
            and patient_benefits_bound(identity) and verified_in_network(benefits)
            and not any(benefits.get(key) for key in ('source_errors', 'coverage_status_conflict',
                        'coverage_dates_invalid', 'historical_only', 'has_secondary'))
            and not guidance.get('source_errors') and not guidance.get('integrity_error')
            and recovery.get('reason_code') not in {'multiple_active_policies', 'same_policy_evidence_conflict'}
            and card.get('status') not in {'conflict', 'multiple_cards', 'mismatch'}
            and not card.get('independent_ecw_check') and not requirement_blocker(result)):
        met_family_cap = (benefits.get('family_oop_zero_applies') is True
                          and benefits.get('family_oop_remaining_cents') == 0
                          and not benefits.get('separate_copay_limit'))
        reason = ('The payer reports $0 remaining on the applicable in-network family out-of-pocket maximum. '
                  if met_family_cap else 'No supported advance is established for the provisional services. ')
        deferred = {**guidance, 'amount_cents': 0, 'status': 'zero_advance', 'basis': 'claim_after_service',
                    'reason': ('Collect $0 at check-in. ' + reason +
                               'Use the CPT candidates for planning and reconcile the performed services with the processed claim.'),
                    'patient_message': 'No payment is requested at check-in. Any final balance follows the claim.',
                    'collection_rule': {'mode': 'clinic_zero_arrival_default',
                                        'reference': 'NMCT booked visit provisional CPT no-advance rule'}}
        deferred.pop('policy_setup_required', None)
        deferred.pop('positive_advance_policy_missing', None)
        return deferred
    selected = result.get('codes') or []
    names = ((result.get('plan_details') or {}).get('stedi') or {}).get('names') or []
    if (amount is None and result.get('payment_mode') == 'insurance'
            and aetna_fees.is_aetna_payer(str(result.get('payer') or ''))
            and result.get('ecw_coverage_active') is True
            and (result.get('appointment_context') or {}).get('place_of_service') == '11'
            and benefits.get('active') is not False and not benefits.get('has_secondary')
            and (benefits.get('coverage_evidence') or {}).get('status') not in {'INACTIVE', 'EXPIRED', 'CONFLICT'}
            and not benefits.get('coverage_status_conflict') and not benefits.get('network_conflict')
            and not benefits.get('source_errors') and benefits.get('network_status') != 'out_of_network'
            and (result.get('card_check') or {}).get('status') != 'conflict'
            and not (result.get('price_range') or {}).get('service_issues')
            and len(selected) == 2 and all(row.get('units') == 1 and not row.get('modifiers') for row in selected)
            and sum(row.get('code') in cpt_rules.NCS_CODES for row in selected) == 1
            and sum(row.get('code') in cpt_rules.EMG_ADD_ONS for row in selected) == 1):
        return {**guidance, 'amount_cents': 0, 'status': 'zero_advance',
                'basis': 'claim_after_service',
                'reason': ('Collect $0.00 at check-in under NMCT’s Aetna EMG no-advance rule. '
                           'The clinic will submit the claim and reconcile any allowed patient share after processing. '
                           'This is a check-in decision; the final patient share is not yet calculated.'),
                'patient_message': 'No payment is requested at arrival. Final responsibility follows the processed Aetna claim.',
                'unresolved_collection_reason': guidance.get('reason'),
                'collection_rule': {'mode': 'clinic_zero_arrival_default',
                                    'reference': 'NMCT Aetna EMG no-advance rule'},
                'policy_setup_required': False}
    context = ' '.join(str(value or '') for value in (
        result.get('reason'), (result.get('appointment_context') or {}).get('appointment_type')))
    if (amount is None and not result.get('collection_policy')
            and not result.get('eligibility_failure')
            and aetna_fees.is_aetna_payer(str(result.get('payer') or ''))
            and names == ['Aetna Medicare Signature (PPO)']
            and re.search(r'\b(?:DBS|deep brain stimulation)\b', context, re.I)
            and len(selected) == 1 and selected[0].get('code') in {'95971', '95983'}
            and benefits.get('active') is True and benefits.get('network_status') == 'in_network'
            and not benefits.get('has_secondary') and not benefits.get('network_conflict')
            and not benefits.get('coverage_status_conflict') and not benefits.get('coverage_dates_invalid')
            and not benefits.get('source_errors') and not benefits.get('historical_only')
            and patient_benefits_bound(identity)
            and (result.get('card_check') or {}).get('status') not in {'conflict', 'multiple_cards'}):
        return {**guidance, 'amount_cents': 0, 'status': 'zero_advance', 'basis': 'claim_after_service',
            'reason': ('Collect $0 at arrival under NMCT’s no-advance rule for unpriced DBS programming. '
                       'Confirm the performed code and time; final patient liability follows the processed claim and Medicare billing protections.'),
            'patient_message': 'No payment is requested at arrival. Final responsibility follows the processed claim and Medicare billing protections.',
            'collection_rule': {'mode': 'clinic_zero_arrival_default',
                                'reference': 'NMCT Aetna Signature PPO DBS no-advance rule'}}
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


def apply_booked(result: dict, guidance: dict, review: dict | None = None) -> dict:
    """Make the terminal insured check-in decision numeric without inventing liability."""
    guidance = apply(result, guidance, review)
    if (result.get('recovery') or {}).get('reason_code') == 'expired_policy':
        return guidance
    if (result.get('payment_mode') != 'insurance' or not result.get('appointment_id')
            or result.get('nmct_fixed_office_copay_advance_enabled') is not True
            or result.get('eligibility_request_state') == 'pending'
            or (result.get('recovery') or {}).get('state') == 'pending'):
        return guidance
    from app.insurance import encounter_summary
    amount = guidance.get('amount_cents')
    if type(amount) is int and amount >= 0:
        summary = encounter_summary.build({**result, 'collection_guidance': guidance}, review)
        if summary.get('collect_today_cents') == amount:
            return guidance
    card = result.get('card_check') or {}
    if card.get('status') in {'conflict', 'multiple_cards'} or card.get('verified_policy_source') == 'ecw':
        return guidance
    # A missing or unsafe advance is a decision to charge nothing upfront.
    # Keep payer and pricing evidence in the full estimate for claim recovery.
    deferred = {**guidance, 'amount_cents': 0, 'status': 'zero_advance',
                'basis': 'claim_after_service',
                'collection_rule': {'mode': 'clinic_zero_arrival_default',
                                    'reference': 'NMCT booked visit claim-first default'},
                'reason': 'Collect $0 at check-in. The available visit evidence does not establish a supported advance; the final balance follows the processed claim.',
                'patient_message': 'No payment is requested at check-in. Any final balance follows the claim.',
                'unresolved_collection_reason': guidance.get('reason')}
    estimate = result.get('visit_fee_estimate')
    if estimate and not guidance.get('integrity_error'):
        deferred['reason'] = ('The estimated share uses the selected services and their reported coinsurance. '
                              'Collect $0 today and reconcile the balance after the claim.')
        deferred['estimated_balance_cents'] = estimate['remaining_cents']
    # Keep a sourced copay visible even when Medicare protections defer collection.
    plan = ((result.get('plan_details') or {}).get('stedi') or {})
    if (plan.get('medicare_hmo_evidence') or plan.get('medicare_ppo_evidence')
            or insurance_product.is_medicare_advantage(plan.get('names'))):
        terms = [(line.get('benefits') or {}) for line in (result.get('price_range') or {}).get('lines') or []]
        amounts = {term.get('copay_cents') for term in terms if term.get('copay_id')}
        if len(amounts) == 1 and all(term.get('copay_id') for term in terms):
            copay = amounts.pop()
            if type(copay) is int and copay > 0 and not guidance.get('source_errors'):
                deferred['reason'] = (f'The payer reports a ${copay / 100:.2f} copay. Collect $0 at check-in. '
                                      'Medicare billing protection or visit coverage remains unresolved. '
                                      'Any patient balance follows the processed claim.')
    for key in ('policy_setup_required', 'positive_advance_policy_missing',
                'published_copay_policy_missing', 'potential_office_collection', 'copay_type',
                'family_balance_confirmation_required'):
        deferred.pop(key, None)
    return deferred
