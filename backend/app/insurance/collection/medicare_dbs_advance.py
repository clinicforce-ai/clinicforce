"""A refundable Part B advance for source-priced DBS services."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from app.insurance.identity import patient_benefits_bound


# CMS RVU26D, Houston locality 18, non-QP, nonfacility POS 11, Oct–Dec 2026.
# This public fee reference is distinct from the clinic-approved fee table.
_OCTOBER_2026_HOUSTON = {'99214': 13741, '95970': 2013}
_CMS_SOURCE = 'https://www.cms.gov/medicare/payment/fee-schedules/physician/pfs-relative-value-files/rvu26d'
_OFFICE = {'99202', '99203', '99204', '99205', '99212', '99213', '99214', '99215'}
_DBS = {'95970', '95983'}


def _allowance(line: dict, day: str, place: str) -> tuple[int, str] | None:
    """Use a dated clinic Medicare fee or the bounded public Houston reference."""
    allowed = line.get('unit_allowed_cents')
    if (line.get('allowed_basis') == 'medicare_fee_schedule'
            and (line.get('rate_resolution') or {}).get('status') == 'RESOLVED'
            and type(allowed) is int and 0 < allowed <= 100_000_000
            and line.get('rate_effective_from')
            and str(line.get('rate_effective_from') or '')[:10] <= day):
        return allowed, 'clinic_approved_medicare'
    if ('2026-10-01' <= day <= '2026-12-31' and place == '11'
            and line.get('code') in _OCTOBER_2026_HOUSTON
            and (line.get('rate_resolution') or {}).get('status') != 'RATE_CONFLICT'):
        return _OCTOBER_2026_HOUSTON[line['code']], 'public_cms_q4_houston'
    return None


def quote(result: dict, review: dict | None = None) -> dict | None:
    """Price one planned unit per eCW code; never state final liability."""
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    codes = result.get('codes') or []
    identity = result.get('identity') or benefits.get('identity') or {}
    active_coverage = [row for row in result.get('coverage_records') or []
                       if row.get('status') == 'active']
    coverage = sorted((row for row in active_coverage if row.get('order') in {1, 2}),
                      key=lambda row: row['order'])
    context = result.get('appointment_context') or {}
    day = str(result.get('service_date') or '')[:10]
    if (len(day) != 10 or context.get('place_of_service') != '11'
            or result.get('payment_mode') != 'insurance'
            or benefits.get('original_medicare') is not True
            or benefits.get('active') is not True
            or benefits.get('service_date_matches') is False
            or not patient_benefits_bound(identity)
            or benefits.get('qmb_status') == 'protected'
            or (result.get('billing_protection') or {}).get('status') == 'qmb'
            or benefits.get('coverage_status_conflict') or benefits.get('coverage_dates_invalid')
            or benefits.get('historical_only') or benefits.get('network_conflict')
            or benefits.get('source_errors') or result.get('eligibility_failure')
            or result.get('refresh_requires_selection') is True
            or (result.get('recovery') or {}).get('reason_code') == 'same_policy_evidence_conflict'
            or (result.get('billing_note') or {}).get('kind') in {'no_collection', 'self_pay'}
            or (result.get('card_check') or {}).get('status') in {'conflict', 'multiple_cards'}
            or (benefits.get('medicare_part_b_secondary') or {}).get('status') == 'reported'
            or (result.get('coordination') or {}).get('status') == 'primacy_reported'
            or len(active_coverage) != 2 or len(coverage) != 2
            or [row['order'] for row in coverage] != [1, 2]
            or not any('medicare' in str(name).casefold() for name in coverage[0].get('payer') or [])
            or not benefits.get('has_secondary')
            or price.get('mode') != 'services' or len(lines) not in {1, 2}
            or len(codes) != len(lines)
            or sum(row.get('code') in _DBS for row in lines) != 1
            or any(row.get('code') not in _DBS | _OFFICE for row in lines)
            or len({row.get('code') for row in lines}) != len(lines)
            or {row.get('code') for row in codes} != {row.get('code') for row in lines}
            or set(result.get('selected_ids') or []) != {row.get('id') for row in lines}
            or any(row.get('units') not in {None, 1} or row.get('modifiers')
                   or row.get('source') != 'eCW scheduled service' for row in codes)
            or any(row.get('units') not in {None, 1} or row.get('modifiers')
                   or (row.get('benefits') or {}).get('source_errors') for row in lines)
            or type(benefits.get('deductible_remaining_cents')) is not int
            or benefits['deductible_remaining_cents'] != 0
            or benefits.get('copay_cents') not in {None, 0}):
        return None
    try:
        percent = Decimal(str(benefits.get('coinsurance_percent')))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not percent.is_finite() or percent != 20:
        return None
    reference_lines = []
    for line in lines:
        allowance = _allowance(line, day, context['place_of_service'])
        if allowance is None:
            return None
        allowed, source = allowance
        reference_lines.append({'code': line['code'], 'allowed_cents': allowed,
                                'primary_coinsurance_cents': int((Decimal(allowed) / 5).quantize(
                                    Decimal('1'), rounding=ROUND_HALF_UP)),
                                'assumed_units': 1, 'source': source})
    total = sum(row['primary_coinsurance_cents'] for row in reference_lines)
    payments = (review or {}).get('payments') or {}
    paid = payments.get('amount_cents') if payments.get('reference') else (
        result.get('arrival_collection') or {}).get('payments_received_cents')
    if paid is not None and (type(paid) is not int or paid < 0):
        return None
    return {'amount_cents': max(0, total - (paid or 0)),
            'primary_medicare_share_cents': total,
            'reference_total_cents': sum(row['allowed_cents'] for row in reference_lines),
            'reference_lines': reference_lines,
            'source': (_CMS_SOURCE if any(row['source'] == 'public_cms_q4_houston'
                                      for row in reference_lines) else 'clinic_approved_medicare_fee_schedule')}


def apply(result: dict, guidance: dict, review: dict | None, *, member_bound: bool,
          source_errors: list, adverse: bool) -> None:
    if not member_bound or source_errors or adverse or guidance.get('basis') == 'qmb_protection':
        return
    evidence = quote(result, review)
    if evidence is None:
        return
    guidance.update(evidence, status='estimated', basis='medicare_dbs_refundable_advance',
        reason=('Collect the provisional Medicare Part B coinsurance for one planned unit of '
                'each selected DBS service, less recorded payments. The additional policy may pay this '
                'share; reconcile both claims and refund any excess. The clinician must confirm '
                'the performed DBS service, time and separately billable E/M.'),
        patient_message=('This is a refundable check-in advance, not your final bill. '
                         'Medicare and the additional plan determine the final amount.'),
        collection_rule={'mode': 'original_medicare_dbs_refundable_advance',
                         'reference': 'CMS October 2026 Houston physician fee schedule and dated Part B benefits'})


def line_share(guidance: dict, line: dict) -> int | None:
    return next((row['primary_coinsurance_cents'] for row in guidance.get('reference_lines') or []
                 if row['code'] == line.get('code')), None)
