"""Reprice older saved visits whose completed empty eCW read was left in Insurance mode."""
import re

from app.insurance import amount_explanation, ecw_billing, practice_prices


def restore_empty_coverage_cash(result: dict, case: dict, practice_id: str | None) -> None:
    source = case['previsit_context'].get('source') or {}
    review = case.get('visit_review') or {}
    if (not practice_id or review.get('payment_mode') is not None
            or result.get('payment_mode') != 'insurance'
            or not ecw_billing.cash_without_coverage(source)
            or result.get('checked_at') or case.get('previsit_discovery')
            or (result.get('benefits') or {}).get('active') is True
            or (result.get('reference_benefits') or {}).get('active') is True):
        return
    result['payment_mode'] = 'cash'
    for key in ('cash_quote', 'cash_schedule', 'practice_cash_source'):
        result.pop(key, None)
    price = result.setdefault('price_range', {})
    price.update(cash_complete=False, cash_min_cents=None, cash_max_cents=None)
    if (price.get('lines') and isinstance(result.get('available_codes'), list)
            and (schedule := practice_prices.current(practice_id, result['service_date']))):
        practice_prices.apply(result, schedule, review)
    practice_prices.apply_visit_quote(result, review)


def apply_unroutable_phcs_cash(result: dict, review: dict | None) -> bool:
    """Show a clinic Cash collection after PHCS payer routing is exhausted."""
    benefits = result.get('benefits') or {}
    recovery = result.get('recovery') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    if (result.get('payment_mode') != 'insurance' or (review or {}).get('payment_mode') is not None
            or not re.match(r'^(?:phcs|multiplan)(?:\s|$)', str(result.get('payer') or ''), re.I)
            or (result.get('eligibility_failure') or {}).get('kind') != 'payer_routing_unresolved'
            or result.get('eligibility_request_state') in {'pending', 'indeterminate'}
            or result.get('checked_at') or benefits.get('active') is not None
            or benefits.get('has_secondary') or benefits.get('coverage_status_conflict')
            or benefits.get('source_errors')
            or recovery.get('state') != 'complete' or recovery.get('exhausted') is not True
            or recovery.get('outcome') not in {'no_match', 'review_needed'}
            or recovery.get('active_policy_count') != 0
            or type(recovery.get('raw_candidate_count')) is not int
            or any(candidate.get('active_medical') is True for candidate in recovery.get('candidates') or [])
            or sum(row.get('status') == 'active' for row in result.get('coverage_records') or []) > 1
            or (result.get('card_check') or {}).get('status') in {'conflict', 'multiple_cards'}
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or len(lines) != 1 or lines[0].get('code') not in {
                '99202', '99203', '99204', '99205', '99212', '99213', '99214', '99215'}
            or lines[0].get('units') != 1
            or not price.get('cash_complete') or price.get('service_issues')
            or type(price.get('cash_min_cents')) is not int
            or not 0 <= price['cash_min_cents'] <= 100_000_000
            or price['cash_min_cents'] != price.get('cash_max_cents')):
        return False
    result['payment_mode'] = 'cash'
    result['cash_fallback'] = {'kind': 'phcs_routing_unresolved', 'reason': (
        'Clinic Cash price for the planned office visit. PHCS/MultiPlan is a network label; the benefit payer '
        'and visit-date coverage remain unverified. Confirm other coverage and the performed CPT before charging.')}
    return True


def finalize_cash_fallback(result: dict, review: dict | None, coverage_conflict: bool) -> None:
    if not coverage_conflict:
        apply_unroutable_phcs_cash(result, review)
    fallback = result.get('cash_fallback')
    if fallback is not None:
        result.pop('emg_option', None)
        fallback.setdefault('reason', 'Clinic self-pay pricing is shown because '
                            + amount_explanation.fallback_cause(result) + '.')
