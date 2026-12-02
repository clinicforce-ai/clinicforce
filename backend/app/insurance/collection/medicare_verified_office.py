"""Refundable primary Part B share for a verified Medicare office visit."""

from decimal import Decimal, InvalidOperation

from app.insurance.collection.requirements import requirement_blocker
from app.insurance.identity import patient_benefits_bound


def _twenty(percent: object) -> bool:
    try:
        value = Decimal(str(percent))
        return value.is_finite() and value == 20
    except (InvalidOperation, TypeError, ValueError):
        return False


def quote(result: dict, review: dict | None = None) -> dict | None:
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    line = lines[0] if len(lines) == 1 else {}
    terms = line.get('benefits') or {}
    policies = sorted((row for row in result.get('coverage_records') or []
                       if row.get('status') == 'active'), key=lambda row: row.get('order') or 999999)
    identity = result.get('identity') or benefits.get('identity') or {}
    day = str(result.get('service_date') or '')[:10]
    fee = line.get('unit_allowed_cents')
    if (result.get('payment_mode') != 'insurance' or result.get('plan') != 'MB'
            or not str(result.get('payer') or '').casefold().startswith('medicare')
            or (result.get('stedi_payer') or {}).get('id') not in {'CMS', 'JDNSN', 'TPTWE'}
            or result.get('eligibility_request_state') != 'complete' or result.get('eligibility_failure')
            or benefits.get('original_medicare') is not True or benefits.get('active') is not True
            or benefits.get('service_date_matches') is False or not patient_benefits_bound(identity)
            or benefits.get('has_secondary') is not True or benefits.get('qmb_status') == 'protected'
            or (result.get('billing_protection') or {}).get('status') == 'qmb'
            or benefits.get('source_errors') or benefits.get('coverage_status_conflict')
            or benefits.get('coverage_dates_invalid') or benefits.get('historical_only')
            or benefits.get('network_conflict') or result.get('refresh_requires_selection') is True
            or (result.get('recovery') or {}).get('reason_code') == 'same_policy_evidence_conflict'
            or (result.get('billing_note') or {}).get('kind') in {'no_collection', 'self_pay'}
            or (result.get('card_check') or {}).get('status') in {'conflict', 'mismatch', 'multiple_cards'}
            or (benefits.get('medicare_part_b_secondary') or {}).get('status') == 'reported'
            or (result.get('coordination') or {}).get('status') in {'primacy_reported', 'primacy_conflict'}
            or (result.get('collection_policy') or {}).get('mode') == 'defer_to_claim'
            or requirement_blocker(result) is not None
            or len(policies) != 2 or [row.get('order') for row in policies] != [1, 2]
            or policies[0].get('id') != (result.get('insurance_details') or {}).get('coverage_id')
            or not any('medicare' in str(name).casefold() for name in policies[0].get('payer') or [])
            or not any(('blue cross' in str(name).casefold() or 'bcbs' in str(name).casefold())
                       for name in policies[1].get('payer') or [])
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or len(day) != 10 or price.get('mode') != 'services' or len(lines) != 1
            or price.get('conditional') or price.get('service_issues')
            or result.get('selected_ids') != [line.get('id')]
            or line.get('code') != '99203' or line.get('units') != 1
            or line.get('modifiers') or line.get('conditions')
            or line.get('allowed_basis') != 'medicare_fee_schedule'
            or (line.get('rate_resolution') or {}).get('status') != 'RESOLVED'
            or type(fee) is not int or not 0 < fee <= 100_000_000
            or line.get('allowed_cents') != fee
            or not line.get('rate_effective_from') or str(line['rate_effective_from'])[:10] > day
            or (line.get('rate_effective_to') and str(line['rate_effective_to'])[:10] < day)
            or terms.get('active') is False or terms.get('service_date_matches') is False
            or any(terms.get(key) for key in ('source_errors', 'coverage_status_conflict',
                                             'coverage_dates_invalid', 'network_conflict', 'historical_only'))
            or benefits.get('deductible_remaining_cents') != 0
            or terms.get('deductible_remaining_cents') != 0
            or benefits.get('copay_cents') not in {None, 0} or terms.get('copay_cents') not in {None, 0}
            or not _twenty(benefits.get('coinsurance_percent'))
            or not _twenty(terms.get('coinsurance_percent'))):
        return None
    share = (fee + 2) // 5
    payments = (review or {}).get('payments') or {}
    paid = payments.get('amount_cents') if payments.get('reference') else (
        result.get('arrival_collection') or {}).get('payments_received_cents')
    if paid is not None and (type(paid) is not int or paid < 0):
        return None
    return {'amount_cents': max(0, share - (paid or 0)),
            'primary_medicare_share_cents': share, 'reference_total_cents': share,
            'reference_fee_cents': fee, 'payments_applied_cents': paid or 0}


def apply(result: dict, guidance: dict, review: dict | None = None) -> None:
    if (guidance.get('basis') != 'claim_after_service' or guidance.get('amount_cents') != 0
            or (guidance.get('collection_rule') or {}).get('mode') != 'original_medicare_office_deferral'):
        return
    evidence = quote(result, review)
    if evidence is None:
        return
    guidance.update(evidence, status='estimated', basis='medicare_verified_office_advance',
        reason=('Collect the refundable 20% Medicare Part B share for provisional CPT 99203, '
                'less recorded payments. Medicare reports a met deductible and 20% coinsurance; '
                'the dated clinic Medicare fee supplies the price. Reconcile the Blue Cross claim '
                'and refund any excess.'),
        patient_message=('This is a refundable Medicare Part B advance, not your final bill. '
                         'Any amount paid by Blue Cross or exceeding the final balance is refunded.'),
        collection_rule={'mode': 'original_medicare_verified_office_advance',
                         'reference': 'Visit-date Original Medicare Part B terms and dated clinic Medicare fee'})
    guidance.setdefault('assumptions', []).append(
        'Blue Cross may pay some or all of the Medicare share; final responsibility follows both claims.')
