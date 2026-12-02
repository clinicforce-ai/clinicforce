"""Clinic-authorized refundable Part B office advance when CMS access is blocked."""

from app.insurance.collection.requirements import requirement_blocker


def quote(result: dict, review: dict | None = None) -> dict | None:
    plan = result.get('planning_estimate') or {}
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    policies = sorted((row for row in result.get('coverage_records') or []
                       if row.get('status') == 'active'), key=lambda row: row.get('order') or 999999)
    fee, share = plan.get('reference_fee_cents'), plan.get('amount_cents')
    if (plan.get('basis') != 'medicare_assumed_met_deductible'
            or plan.get('collectable') is not False
            or result.get('payment_mode') != 'insurance' or result.get('plan') != 'MB'
            or not str(result.get('payer') or '').casefold().startswith('medicare')
            or result.get('eligibility_request_state') != 'rejected'
            or (result.get('eligibility_failure') or {}).get('kind') != 'cms_us_ip_restriction'
            or (result.get('stedi_payer') or {}).get('id') not in {'CMS', 'JDNSN', 'TPTWE'}
            or benefits.get('active') is not None or result.get('ecw_coverage_active') is not True
            or benefits.get('qmb_status') == 'protected'
            or (result.get('billing_protection') or {}).get('status') == 'qmb'
            or benefits.get('source_errors') or benefits.get('coverage_status_conflict')
            or benefits.get('coverage_dates_invalid') or benefits.get('historical_only')
            or result.get('refresh_requires_selection') is True
            or (result.get('billing_note') or {}).get('kind') in {'no_collection', 'self_pay'}
            or (result.get('card_check') or {}).get('status') in {'conflict', 'mismatch', 'multiple_cards'}
            or (result.get('recovery') or {}).get('reason_code') == 'same_policy_evidence_conflict'
            or (benefits.get('medicare_part_b_secondary') or {}).get('status') == 'reported'
            or (result.get('coordination') or {}).get('status') == 'primacy_reported'
            or requirement_blocker(result) is not None
            or len(policies) != 2 or [row.get('order') for row in policies] != [1, 2]
            or not any('medicare' in str(name).casefold() for name in policies[0].get('payer') or [])
            or not any(('blue cross' in str(name).casefold() or 'bcbs' in str(name).casefold())
                       for name in policies[1].get('payer') or [])
            or price.get('mode') != 'services' or len(lines) != 1
            or price.get('service_issues') or lines[0].get('code') != '99203'
            or lines[0].get('units') != 1 or lines[0].get('modifiers')
            or (lines[0].get('benefits') or {}).get('source_errors')
            or type(fee) is not int or not 0 < fee <= 100_000_000
            or type(share) is not int or share != (fee + 2) // 5):
        return None
    payments = (review or {}).get('payments') or {}
    paid = payments.get('amount_cents') if payments.get('reference') else (
        result.get('arrival_collection') or {}).get('payments_received_cents')
    if paid is not None and (type(paid) is not int or paid < 0):
        return None
    return {'amount_cents': max(0, share - (paid or 0)),
            'reference_total_cents': share, 'reference_fee_cents': fee,
            'payments_applied_cents': paid or 0}


def apply(result: dict, guidance: dict, review: dict | None = None) -> None:
    if guidance.get('amount_cents') is not None:
        return
    evidence = quote(result, review)
    if evidence is None:
        return
    guidance.update(evidence, status='estimated', basis='medicare_assumed_office_advance',
        reason=('Collect the refundable 20% Part B advance for provisional CPT 99203 using the '
                'dated clinic Medicare fee and a clinic-assumed met deductible. The CMS check was '
                'rejected; reconcile Medicare and Blue Cross claims and refund any excess.'),
        patient_message=('This is a refundable check-in advance based on an assumed met Part B '
                         'deductible, not your final bill. Any excess is refunded after the claims.'),
        collection_rule={'mode': 'original_medicare_assumed_office_advance',
                         'reference': 'Clinic-directed met-deductible assumption and dated Medicare fee'})
    guidance.setdefault('assumptions', []).extend([
        'The Part B deductible is assumed met; the rejected CMS check returned no benefit balance.',
        'The Blue Cross policy may pay some or all of this share; refund any excess after both claims.',
        'Known QMB protection blocks this advance. The rejected check did not establish QMB status.'])
