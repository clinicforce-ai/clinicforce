"""Family-tier Aetna HSA office visit advance across priced E/M alternatives."""
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from app.insurance.benefit_review import selected_service_blocker
from app.insurance.collection.requirements import requirement_blocker
from app.insurance.identity import patient_benefits_bound
from app.insurance.network_participation import verified_in_network

BASIS = 'aetna_hsa_office_advance'
PRODUCT = 'HSA Aetna Choice POS II'


def quote(result: dict, review: dict | None = None) -> dict | None:
    benefits = result.get('benefits') or {}
    identity = result.get('identity') or benefits.get('identity') or {}
    plan = (result.get('plan_details') or {}).get('stedi') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    card = result.get('card_check') or {}
    coverage = benefits.get('coverage_evidence') or {}
    try:
        day = date.fromisoformat(result.get('service_date') or '')
        response_day = date.fromisoformat((benefits.get('returned_service_dates') or {}).get('start') or '')
    except ValueError:
        return None
    current = day == response_day and benefits.get('service_date_matches') is True
    earlier = 1 <= (day - response_day).days <= 7 and benefits.get('service_date_matches') is False
    if (not (current or earlier) or result.get('payment_mode') != 'insurance'
            or not result.get('appointment_id') or not result.get('checked_at')
            or result.get('eligibility_request_state') != 'complete' or result.get('eligibility_failure')
            or result.get('nmct_fixed_office_copay_advance_enabled') is not True
            or str(result.get('payer') or '').casefold() != 'aetna' or plan.get('names') != [PRODUCT]
            or result.get('billing_note') or (result.get('collection_policy') or {}).get('mode') == 'defer_to_claim'
            or benefits.get('active') is not True or not verified_in_network(benefits)
            or not patient_benefits_bound(identity) or coverage.get('status') != 'ACTIVE'
            or coverage.get('start') and coverage['start'] > day.isoformat()
            or coverage.get('end') and coverage['end'] < day.isoformat()
            or any(benefits.get(key) for key in ('network_conflict', 'coverage_status_conflict',
                'coverage_dates_invalid', 'historical_only', 'source_errors', 'has_secondary',
                'deductible_remaining_conflict_ids', 'oop_remaining_conflict_ids',
                'separate_copay_limit', 'unresolved_limit_ids'))
            or benefits.get('qmb_status') == 'protected' or card.get('conflicts')
            or card.get('status') in {'conflict', 'mismatch', 'multiple_cards'}
            or card.get('independent_ecw_check') or result.get('refresh_requires_selection')
            or (result.get('recovery') or {}).get('reason_code') in {'multiple_active_policies', 'same_policy_evidence_conflict'}
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or requirement_blocker(result) or result.get('selected_ids')
            or price.get('mode') != 'alternatives' or price.get('service_issues')
            or len(lines) not in {2, 3, 4}):
        return None

    # Aetna's scoped family office rows include both in-person specialist and
    # telemedicine services. Require an express specialist visit/evaluation.
    rows = benefits.get('reported_options') or []
    office = [row for row in rows if row.get('kind') in {'copay', 'coinsurance'}
              and row.get('service_type_code') == '98' and row.get('network') == 'IN_NETWORK'
              and not row.get('procedure_code') and not row.get('diagnosis_scoped')
              and not row.get('quantity')
              and (not row.get('places_of_service') or '11' in row['places_of_service'])]
    copays = [row for row in office if row['kind'] == 'copay']
    coinsurance = [row for row in office if row['kind'] == 'coinsurance']
    if (len(copays) != 1 or len(coinsurance) != 1
            or any(row.get('coverage_level') != 'FAMILY'
                   or 'specialist visit or evaluation' not in str(row.get('payer_note') or '').casefold()
                   for row in office)
            or copays[0].get('amount_cents') != 0):
        return None
    try:
        percent = Decimal(str(coinsurance[0].get('percent')))
    except InvalidOperation:
        return None
    if not percent.is_finite() or not 0 < percent <= 100:
        return None

    # A $0 annual individual limit plus a $0 remaining balance is the
    # family-tier placeholder pattern, not an exhausted positive individual
    # ceiling. Require both family annual and remaining amounts from this plan.
    plan_index = copays[0].get('plan_index')
    if type(plan_index) is not int or coinsurance[0].get('plan_index') != plan_index:
        return None

    def balance(kind, level, network, period):
        found = [row for row in rows if row.get('kind') == kind
                 and row.get('service_type_code') == '30'
                 and row.get('plan_association') == 'medical'
                 and row.get('plan_index') == plan_index
                 and row.get('coverage_level') == level and row.get('network') == network
                 and row.get('time_period') == period]
        return found[0].get('amount_cents') if len(found) == 1 else None

    family_deductible = balance('deductible', 'FAMILY', 'IN_NETWORK', 'CALENDAR_YEAR')
    family_oop = balance('out_of_pocket', 'FAMILY', 'IN_NETWORK', 'CALENDAR_YEAR')
    cap = balance('out_of_pocket', 'FAMILY', 'IN_NETWORK', 'REMAINING')
    if (type(family_deductible) is not int or family_deductible <= 0
            or type(family_oop) is not int or family_oop <= 0
            or type(cap) is not int or not 0 <= cap <= family_oop
            or balance('deductible', 'FAMILY', 'IN_NETWORK', 'REMAINING') != 0
            or any(balance('deductible', 'INDIVIDUAL', 'IN_NETWORK', period) != 0
                   or balance('out_of_pocket', 'INDIVIDUAL', 'IN_AND_OUT_OF_NETWORK', period) != 0
                   for period in ('CALENDAR_YEAR', 'REMAINING'))
            or any(row.get('kind') == 'out_of_pocket' and row.get('coverage_level') == 'INDIVIDUAL'
                   and row.get('network') == 'IN_NETWORK' for row in rows)
            or benefits.get('oop_remaining_cents') is not None):
        return None

    codes = {row.get('code') for row in result.get('codes') or []}
    if codes != {line.get('code') for line in lines} or len(codes) != len(lines):
        return None
    # In the earlier-date scenario only, ignore the expected date mismatch.
    blockers = [selected_service_blocker('in_network', identity, [line]) for line in lines]
    if any(blocker and (current or blocker[0] != 'service_date_mismatch') for blocker in blockers):
        return None
    amounts = []
    for line in lines:
        terms = line.get('benefits') or {}
        fee = line.get('allowed_cents')
        if (line.get('code') not in {'99202', '99203', '99204', '99205'}
                or line.get('units') != 1 or line.get('modifiers') or line.get('conditions')
                or line.get('allowed_basis') != 'aetna_fee_schedule'
                or (line.get('rate_resolution') or {}).get('status') != 'RESOLVED'
                or type(fee) is not int or fee <= 0
                or any(terms.get(key) for key in ('source_errors', 'unresolved_limit_ids', 'diagnosis_unverified_ids',
                                                 'separate_copay_limit', 'coverage_status_conflict',
                                                 'coverage_dates_invalid', 'historical_only', 'has_secondary', 'network_conflict'))):
            return None
        share = int((Decimal(fee) * percent / 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        amounts.append(min(cap, share))
    payments = (review or {}).get('payments') or {}
    paid = (payments.get('amount_cents') if payments.get('reference') else
            (result.get('arrival_collection') or {}).get('payments_received_cents'))
    if paid is not None and (type(paid) is not int or paid < 0):
        return None
    low, high = min(amounts), max(amounts)
    return {'amount_cents': max(0, low - (paid or 0)) if current else 0,
            'reference_total_cents': low, 'high_cents': high, 'coinsurance_percent': str(percent),
            'current': current, 'payer_response_date': response_day.isoformat()}


def apply(result: dict, guidance: dict, review: dict | None) -> dict:
    if guidance.get('amount_cents') is not None:
        return guidance
    decision = quote(result, review)
    if not decision:
        return guidance
    low, high = decision['reference_total_cents'], decision['high_cents']
    range_text = f"${low / 100:.2f}–${high / 100:.2f}"
    percent = decision['coinsurance_percent']
    reason = (f'The family deductible is met. The reported {percent}% specialist office coinsurance gives '
              f'{range_text} across the priced E/M alternatives, capped by the family out-of-pocket balance. ')
    financial = {'range_min_cents': low, 'range_max_cents': high,
                 'office_alternative_coinsurance_percent': percent}
    if not decision['current']:
        return {**guidance, **financial, 'amount_cents': 0, 'status': 'zero_advance', 'basis': 'claim_after_service',
                'collection_rule': {'mode': 'clinic_zero_arrival_default',
                                    'reference': 'Aetna HSA earlier-date office coinsurance deferral'},
                'reason': reason + 'Collect $0 at check-in until the automatic visit-date eligibility check returns.',
                'patient_message': 'No payment is requested on the earlier-date estimate.'}
    return {**guidance, **financial, 'amount_cents': decision['amount_cents'], 'status': 'estimated',
            'basis': BASIS, 'reference_total_cents': low,
            'collection_rule': {'mode': BASIS, 'reference': 'Visit-date Aetna family office benefit and clinic fee schedule'},
            'reason': reason + f'Collect the lowest priced proposed office share of ${low / 100:.2f}, less verified payments, '
                               'as a refundable advance. The billed CPT and final balance follow the claim.',
            'patient_message': 'This refundable advance will be applied to the processed insurance claim.'}
