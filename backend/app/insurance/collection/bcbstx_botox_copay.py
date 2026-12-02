"""Refundable check-in advance from a bound BCBS Texas office-injection copay."""

import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from app.insurance.identity import patient_benefits_bound
from app.insurance.network_participation import verified_in_network


def apply(result: dict, guidance: dict, review: dict | None, *, member_bound: bool,
          source_errors: list, adverse: bool, same_policy_conflict: bool) -> None:
    benefits = result.get('benefits') or {}
    policy = result.get('collection_policy') or {}
    card = result.get('card_check') or {}
    price = result.get('price_range') or {}
    identity = result.get('identity') or benefits.get('identity') or {}
    if (guidance.get('amount_cents') is not None or source_errors or adverse or same_policy_conflict
            or not member_bound or result.get('payment_mode') != 'insurance'
            or (result.get('stedi_payer') or {}).get('id') != 'QDTRP'
            or ((result.get('plan_details') or {}).get('stedi') or {}).get('names') != ['PREFERRED PROVIDER OPTION MEDICAL']
            or (result.get('service_plan') or {}).get('kind') != 'botox'
            or result.get('service_selection_status') != 'preview'
            or result.get('codes') or result.get('selected_ids') or price.get('lines')
            or result.get('separate_em_planned') or result.get('reference_benefits')
            or result.get('eligibility_request_state') not in {None, 'complete'}
            or not re.search(r'\b(?:botox|btx)\b.*\binjection\b|\binjection\b.*\b(?:botox|btx)\b',
                             str((result.get('appointment_context') or {}).get('appointment_type') or ''), re.I)
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or '98' not in (result.get('requested_service_types') or [])
            or benefits.get('active') is not True or benefits.get('service_date_matches') is False
            or not verified_in_network(benefits) or benefits.get('has_secondary')
            or benefits.get('network_conflict') or benefits.get('coverage_status_conflict')
            or benefits.get('coverage_dates_invalid') or benefits.get('historical_only')
            or benefits.get('oop_remaining_conflict_ids')
            or (result.get('recovery') or {}).get('reason_code') in
               {'multiple_active_policies', 'same_policy_evidence_conflict'}
            or result.get('refresh_requires_selection') is True
            or card.get('status') in {'conflict', 'mismatch', 'multiple_cards'}
            or card.get('conflicts') or card.get('independent_ecw_check') is True
            or not patient_benefits_bound(benefits.get('identity'))
            or benefits['identity'].get('binding') != identity.get('binding')
            or policy.get('mode') != 'collect_supported_advance'
            or not all(policy.get(key) for key in ('approved_by', 'approved_at', 'reference'))
            or (result.get('billing_note') or {}).get('kind') == 'no_collection'):
        return
    try:
        age = date.fromisoformat(result['service_date']) - date.fromisoformat(result['checked_at'][:10])
    except (KeyError, TypeError, ValueError):
        return
    if not timedelta(0) <= age <= timedelta(days=31):
        return

    rows = benefits.get('reported_options') or []
    def injection(row: dict) -> bool:
        return (row.get('service_type_code') == 'BY' and row.get('network') == 'IN_NETWORK'
                and row.get('plan_association') == 'medical'
                and row.get('coverage_level') == 'INDIVIDUAL'
                and '11' in (row.get('places_of_service') or [])
                and str(row.get('payer_note') or '').strip().upper() == 'INJECTIONS - PROFESSIONAL')
    by_terms = [row for row in rows if row.get('service_type_code') == 'BY'
                and row.get('kind') in {'copay', 'coinsurance', 'deductible'}
                and row.get('network') == 'IN_NETWORK'
                and row.get('plan_association') == 'medical'
                and row.get('coverage_level') == 'INDIVIDUAL'
                and '11' in (row.get('places_of_service') or [])]
    if any(not injection(row) for row in by_terms):
        return
    copays = [row for row in by_terms if row.get('kind') == 'copay']
    coinsurance = [row for row in by_terms if row.get('kind') == 'coinsurance']
    deductible = [row for row in by_terms if row.get('kind') == 'deductible']
    oop = {level: [row for row in rows if row.get('kind') == 'out_of_pocket'
            and row.get('service_type_code') == '30' and row.get('network') == 'IN_NETWORK'
            and row.get('plan_association') == 'medical' and row.get('coverage_level') == level
            and row.get('time_period') == 'REMAINING']
           for level in ('INDIVIDUAL', 'FAMILY')}
    if (len(copays) != 1 or len(coinsurance) != 1 or deductible
            or copays[0].get('time_period') not in {'DAY', 'VISIT'}
            or any(len(items) != 1 for items in oop.values())):
        return
    sources = [copays[0], coinsurance[0], *oop['INDIVIDUAL'], *oop['FAMILY']]
    if len({row.get('plan_index') for row in sources}) != 1 or sources[0].get('plan_index') is None:
        return
    copay = copays[0].get('amount_cents')
    limits = [items[0].get('amount_cents') for items in oop.values()]
    try:
        if Decimal(str(coinsurance[0]['percent'])) != 0:
            return
    except (KeyError, InvalidOperation, TypeError):
        return
    if (type(copay) is not int or not 0 < copay <= 100_000_000
            or any(type(limit) is not int or limit < copay for limit in limits)):
        return
    payments = (review or {}).get('payments') or {}
    paid = (payments.get('amount_cents') if payments.get('reference') else
            (result.get('arrival_collection') or {}).get('payments_received_cents'))
    if paid is not None and (type(paid) is not int or paid < 0):
        return
    amount = max(0, copay - (paid or 0))
    guidance.update(amount_cents=amount, status='estimate', basis='injection_copay_advance',
        scope='injection_only',
        reason=(f'Collect ${amount / 100:,.2f} as a refundable advance for the planned office injection. '
                f'The patient-bound BCBS Texas response reports a ${copay / 100:,.2f} in-network '
                'professional injection copay and 0% injection coinsurance. The surgical benefit is '
                'different; the performed CPT, exact allowance, authorization and final patient share '
                'follow documentation and the processed claim. Refund any excess.'),
        patient_message='This injection advance will be reconciled with the processed insurance claim; any excess is refunded.',
        collection_rule={'mode': 'bcbstx_botox_injection_copay_advance',
                         'reference': 'BCBS Texas medical-plan professional injection copay and clinic advance policy'})
    guidance.pop('policy_setup_required', None)
    guidance.pop('positive_advance_policy_missing', None)
