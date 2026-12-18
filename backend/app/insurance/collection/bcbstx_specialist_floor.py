"""Conservative office advance when one Blue Access specialist tier is unknown."""

import re

from app.insurance.collection.requirements import requirement_blocker
from app.insurance.identity import patient_benefits_bound
from app.insurance.network_participation import verified_in_network
from app.insurance.provider_specialty import office_role


_COPAY_NOTES = {
    'SPECIALIST ANTHEM DIAMOND PROVIDER': 'diamond',
    'SPECIALIST': 'standard',
    'ANTHEM DIAMOND PROVIDER INCLUSIONS FAMILY PLANNING': 'family_planning_diamond',
    'INCLUSIONS FAMILY PLANNING': 'family_planning_standard',
}
_COPAY_AMBIGUITY = ('The insurer returned different copay rows for this service. '
                    'Their amounts or visit conditions differ, and the reply did not identify which one applies to this visit.')
_COPAY_ACTION = 'Confirm which copay or coinsurance term applies, including any visit-count conditions.'
_REFERRAL_ACTION = "Confirm the plan's referral requirement and, if required, that a referral is on file."


def apply(result: dict, guidance: dict, review: dict | None = None) -> None:
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    policy = result.get('collection_policy') or {}
    identity = result.get('identity') or benefits.get('identity') or {}
    card = result.get('card_check') or {}
    lines = price.get('lines') or []
    reason = str(result.get('reason') or (result.get('appointment_context') or {}).get('reason') or '')
    day = str(result.get('service_date') or '')
    if (guidance.get('amount_cents') is not None or result.get('payment_mode') != 'insurance'
            or (result.get('stedi_payer') or {}).get('id') != 'QDTRP'
            or ((result.get('plan_details') or {}).get('stedi') or {}).get('names') != ['BLUE ACCESS PPO']
            or result.get('nmct_fixed_office_copay_advance_enabled') is not True
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or office_role(((result.get('appointment_context') or {}).get('rendering_provider') or {}).get('roles') or []) != 'specialist'
            or not reason or re.search(r'\b(?:family planning|contracept\w*|fertility|steriliz\w*|pregnan\w*)\b', reason, re.I)
            or price.get('mode') != 'alternatives' or price.get('service_issues')
            or result.get('service_selection_status') != 'preview' or result.get('selected_ids')
            or len(lines) < 2 or len(lines) != len(result.get('codes') or [])
            or {line.get('id') for line in lines} != {code.get('id') for code in result.get('codes') or []}
            or any(line.get('code') not in {'99202', '99203', '99204', '99205'}
                   or line.get('units') != 1 or line.get('modifiers')
                   for line in lines)
            or any(code.get('source') != 'conditional office E/M alternative'
                   for code in result.get('codes') or [])
            or benefits.get('active') is not True or benefits.get('service_date_matches') is False
            or (result.get('checked_at') or '')[:10] != day
            or (benefits.get('coverage_evidence') or {}).get('status') != 'ACTIVE'
            or not patient_benefits_bound(identity) or not verified_in_network(benefits)
            or (result.get('network_evidence') or {}).get('decision') != 'confirmed_participating'
            or benefits.get('has_secondary') or benefits.get('historical_only')
            or benefits.get('coverage_status_conflict') or benefits.get('coverage_dates_invalid')
            or benefits.get('network_conflict') or benefits.get('source_errors')
            or benefits.get('review_reasons') not in (
                [_COPAY_AMBIGUITY, _COPAY_ACTION, _REFERRAL_ACTION],
                [_COPAY_AMBIGUITY, _COPAY_ACTION])
            or result.get('refresh_requires_selection') is True
            or (result.get('billing_note') or {}).get('kind') == 'no_collection'
            or card.get('status') in {'conflict', 'mismatch', 'multiple_cards'}
            or card.get('conflicts') or card.get('independent_ecw_check') is True
            or policy.get('mode') != 'collect_supported_advance'
            or not all(policy.get(key) for key in ('approved_by', 'approved_at', 'reference'))
            or requirement_blocker(result) is not None):
        return

    rows = [row for row in benefits.get('reported_options') or []
            if row.get('service_type_code') == '98' and row.get('network') in {'IN_NETWORK', 'Y'}
            and row.get('coverage_level') == 'INDIVIDUAL'
            and row.get('kind') in {'copay', 'deductible', 'coinsurance'}]
    if (not rows or len({row.get('plan_index') for row in rows}) != 1
            or rows[0].get('plan_index') is None
            or any(row.get('plan_association') != 'medical'
                   or row.get('places_of_service') and '11' not in row['places_of_service']
                   for row in rows)):
        return
    copays = [row for row in rows if row.get('kind') == 'copay']
    deductibles = [row for row in rows if row.get('kind') == 'deductible']
    if (len(copays) != 4 or len(deductibles) != 4
            or any(row.get('kind') == 'coinsurance' for row in rows)
            or any(row.get('time_period') != 'VISIT' or type(row.get('amount_cents')) is not int
                   or row['amount_cents'] <= 0 for row in copays)
            or any(row.get('time_period') != 'CALENDAR_YEAR' or row.get('amount_cents') != 0
                   for row in deductibles)):
        return
    by_note = {str(row.get('payer_note') or '').strip().upper(): row for row in copays}
    deductible_notes = {str(row.get('payer_note') or '').strip().upper() for row in deductibles}
    if (set(by_note) != set(_COPAY_NOTES) or len(by_note) != len(copays)
            or deductible_notes != set(_COPAY_NOTES)):
        return
    options = sorted([by_note['SPECIALIST ANTHEM DIAMOND PROVIDER']['amount_cents'],
                      by_note['SPECIALIST']['amount_cents']])
    if (options[0] >= options[1]
            or any((row.get('benefits') or {}).get('active') is not True
                   or (row.get('benefits') or {}).get('deductible_applies') is not False
                   or (row.get('benefits') or {}).get('source_errors')
                   or (row.get('benefits') or {}).get('review_reasons') not in
                      ([_COPAY_AMBIGUITY, _COPAY_ACTION, _REFERRAL_ACTION],
                       [_COPAY_AMBIGUITY, _COPAY_ACTION], [])
                   or any(issue not in {_COPAY_AMBIGUITY, _COPAY_ACTION}
                          for issue in row.get('issues') or [])
                   for row in lines)):
        return
    caps = [options[0]]
    for value in [benefits.get('oop_remaining_cents'),
                  *(row.get('allowed_cents') for row in lines),
                  *((row.get('benefits') or {}).get('oop_remaining_cents') for row in lines)]:
        if value is not None:
            if type(value) is not int or value < 0:
                return
            caps.append(value)
    if type(benefits.get('oop_remaining_cents')) is not int or benefits['oop_remaining_cents'] <= 0:
        return
    payments = (review or {}).get('payments') or {}
    paid = payments.get('amount_cents') if payments.get('reference') else (
        (result.get('arrival_collection') or {}).get('payments_received_cents'))
    if paid is not None and (type(paid) is not int or paid < 0):
        return
    amount = max(0, min(caps) - (paid or 0))
    guidance.update(amount_cents=amount, status='estimated', basis='bcbstx_specialist_tier_floor',
        payer_reported_office_copay_options_cents=options,
        reason=('Collect the lower of the two payer-reported specialist office copays as a refundable '
                'advance because this clinician’s Anthem Diamond tier is unverified. The standard '
                'specialist copay may be higher. This visit is planned as one office consultation; '
                'select the supported CPT before billing, reconcile the processed claim and refund any excess.'),
        patient_message='This refundable office advance will be applied to the processed insurance claim.',
        collection_rule={'mode': 'bcbstx_specialist_tier_floor',
                         'reference': 'Patient-bound Blue Access PPO STC 98 specialist tier copays and approved clinic advance policy'})
    guidance.pop('policy_setup_required', None)
    guidance.pop('positive_advance_policy_missing', None)
    if paid is None:
        guidance.setdefault('assumptions', []).append(
            'No prior payments or credits were deducted because the clinic ledger is unavailable; verify any receipt before collecting.')


def deductible_office_quote(result: dict) -> int | None:
    """One booked PPO office visit, using the lowest fully deductible priced scenario."""
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    codes = result.get('codes') or []
    policy = result.get('collection_policy') or {}
    card = result.get('card_check') or {}
    deductible = benefits.get('deductible_remaining_cents')
    oop = benefits.get('oop_remaining_cents')
    appointment = result.get('appointment_context') or {}
    if (result.get('payment_mode') != 'insurance' or result.get('prebooking')
            or result.get('nmct_fixed_office_copay_advance_enabled') is not True
            or (result.get('stedi_payer') or {}).get('id') != 'QDTRP'
            or ((result.get('plan_details') or {}).get('stedi') or {}).get('names') != ['PREFERRED_PROVIDER_ORG_(PPO)']
            or appointment.get('place_of_service') != '11'
            or office_role((appointment.get('rendering_provider') or {}).get('roles') or []) != 'specialist'
            or not result.get('reason') or result.get('selected_ids')
            or result.get('service_selection_status') != 'preview'
            or price.get('mode') != 'alternatives' or price.get('complete') is not True
            or price.get('conditional') or price.get('service_issues')
            or len(lines) < 2 or len(lines) != len(codes)
            or {line.get('id') for line in lines} != {code.get('id') for code in codes}
            or len({line.get('code') for line in lines}) != len(lines)
            or len({str(line.get('code'))[:4] for line in lines}) != 1
            or any(code.get('source') != 'conditional office E/M alternative' for code in codes)
            or not verified_in_network(benefits) or benefits.get('has_secondary')
            or (result.get('network_evidence') or {}).get('decision') != 'confirmed_participating'
            or benefits.get('coverage_level') != 'individual'
            or benefits.get('copay_cents') is not None or benefits.get('qmb_status') == 'protected'
            or type(deductible) is not int or deductible <= 0
            or type(oop) is not int or oop <= 0
            or not benefits.get('deductible_id') or not benefits.get('oop_id')
            or card.get('status') in {'conflict', 'mismatch', 'multiple_cards'}
            or card.get('conflicts') or card.get('independent_ecw_check')
            or policy.get('mode') != 'collect_supported_advance'
            or not all(policy.get(key) for key in ('approved_by', 'approved_at', 'reference'))):
        return None

    office_codes = {str(n) for n in (*range(99202, 99206), *range(99212, 99216))}
    amounts = []
    for line in lines:
        terms = line.get('benefits') or {}
        calculation = line.get('calculation') or {}
        fee = line.get('allowed_cents')
        if (line.get('code') not in office_codes or line.get('units') != 1 or line.get('modifiers')
                or line.get('issues') or line.get('conditions')
                or line.get('allowed_basis') not in {'clinic_contract', 'bcbstx_rate_fallback'}
                or (line.get('rate_resolution') or {}).get('status') != 'RESOLVED'
                or type(fee) is not int or not 0 < fee <= min(deductible, oop)
                or terms.get('active') is not True or terms.get('network_status') != 'in_network'
                or terms.get('copay_cents') is not None
                or terms.get('deductible_applies') is not True
                or terms.get('deductible_remaining_cents') != deductible
                or terms.get('oop_remaining_cents') != oop
                or terms.get('deductible_id') != benefits['deductible_id']
                or terms.get('oop_id') != benefits['oop_id']
                or terms.get('deductible_balance_scope') == 'family_fallback'
                or terms.get('oop_balance_scope') == 'family_fallback'
                or terms.get('separate_copay_limit')
                or str(terms.get('coinsurance_percent')) not in {'20', '20.0', '20.00'}
                or calculation.get('patient_cents') != fee
                or calculation.get('deductible_cents') != fee
                or any(calculation.get(key) != 0 for key in ('copay_cents', 'coinsurance_cents', 'coinsurance_base_cents'))):
            return None
        amounts.append(fee)
    if (min(amounts), max(amounts)) != (price.get('patient_min_cents'), price.get('patient_max_cents')):
        return None
    return min(amounts)


def apply_deductible_office(result: dict, guidance: dict, review: dict | None, *, safe: bool) -> None:
    if not safe or guidance.get('amount_cents') is not None or result.get('billing_note'):
        return
    amount = deductible_office_quote(result)
    if amount is None or (result.get('billing_protection') or {}).get('status') == 'qmb':
        return
    payments = (review or {}).get('payments') or {}
    paid = (payments.get('amount_cents') if payments.get('reference') else
            (result.get('arrival_collection') or {}).get('payments_received_cents'))
    if paid is not None and (type(paid) is not int or paid < 0):
        return
    policy = result['collection_policy']
    guidance.update(amount_cents=max(0, amount - (paid or 0)), status='estimated',
        basis='bcbstx_refundable_advance', reference_total_cents=amount,
        reason=(f'Collect the lowest priced anticipated office visit, ${amount / 100:.2f}, as a refundable advance, '
                'less any verified prior payment. The clinic fee is fully within the remaining individual '
                'deductible and out-of-pocket balance, assuming the office deductible applies under clinic policy. '
                'There is no post-deductible coinsurance base. The final CPT and allowance follow the claim; '
                'apply the advance and refund any excess.'),
        patient_message='This refundable office advance will be applied to the processed insurance claim.',
        collection_rule={'mode': 'bcbstx_office_alternative_advance',
                         'reference': policy['reference'], 'approved_at': policy['approved_at']})
    guidance.pop('policy_setup_required', None)
    if paid is None:
        guidance.setdefault('assumptions', []).append(
            'No prior payments or credits were deducted because the clinic ledger is unavailable; verify any receipt before collecting.')
