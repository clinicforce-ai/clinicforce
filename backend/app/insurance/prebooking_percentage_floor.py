"""Prove a conservative pure-coinsurance advance from selected payer evidence."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from app.insurance import prebooking_invariants


_APPROVED_RATE_BASES = {'clinic_contract', 'aetna_fee_schedule', 'payer_fee_schedule', 'medicare_fee_schedule',
                        'bcbstx_rate_fallback', 'bcbstx_published_reference', 'prior_contract_reference',
                        'medicare_fee_benchmark', 'clinic_cash_schedule_reference'}
_FINANCIAL_ISSUES = {
    'Resolve the preceding service before allocating the remaining visit balances.',
    'Remaining individual deductible and out-of-pocket values are required.',
    'The applicable remaining out-of-pocket balance is required.',
}


def _nonbinding_oop(terms: dict, upper: int) -> tuple[int, list[str]] | None:
    """Require all potentially controlling current caps to cover the visit."""
    from app.insurance import prebooking_category_limits
    if category := prebooking_category_limits.nonbinding_floor(terms, upper):
        return category
    if terms.get('separate_copay_limit') or terms.get('family_oop_zero_applies'):
        return None
    levels = ((terms.get('accumulator_evidence') or {}).get('oop') or {}).get('in_network') or {}
    scope = terms.get('oop_balance_scope')
    if scope == 'family_rule_unverified' and not {'individual', 'family'} <= levels.keys():
        return None
    balances, sources = [], []
    for level in levels.values():
        amount = level.get('remaining_cents')
        if level.get('conflict') or type(amount) is not int or amount < upper or not level.get('evidence_ids'):
            return None
        balances.append(amount)
        sources.extend(level['evidence_ids'])
    remaining = terms.get('oop_remaining_cents')
    if type(remaining) is int:
        if remaining < upper or not terms.get('oop_id'):
            return None
        balances.append(remaining)
        sources.append(terms['oop_id'])
    elif scope != 'family_rule_unverified':
        return None
    if 'family' not in levels and terms.get('family_oop_id'):
        family = terms.get('family_oop_remaining_cents')
        if type(family) is not int or family < upper:
            return None
        balances.append(family)
        sources.append(terms['family_oop_id'])
    if not balances or scope in {'family_fallback', 'conflict'}:
        return None
    if terms.get('oop_remaining_conflict_ids') or terms.get('oop_annual_conflict_ids'):
        return None
    return min(balances), list(dict.fromkeys(sources))


def percentage_line_floor(terms: dict, line: dict, rules: dict, upper: int) -> dict | None:
    """Evaluate the zero-deductible bound with the existing cent calculator.

    For a zero or unreported copay and a percentage between zero and 100, applying
    any deductible to a line can only increase patient cost before the OOP cap.
    The cap is proven nonbinding even if every line charged its full allowance.
    This mathematical lower bound leaves the actual deductible rule unresolved.
    """
    missing_copay = terms.get('copay_cents') is None and not terms.get('copay_id')
    if missing_copay and (terms.get('service_coverage_confirmed') is not True
            or terms.get('service_date_matches') is not True
            or terms.get('copay_conflict_ids') or terms.get('cost_share') == 'copay'
            or any(row.get('kind') == 'copay' for row in terms.get('reported_options') or [])):
        return None
    if (type(upper) is not int or not 0 < upper <= 100_000_000
            or terms.get('network_status') != 'in_network' or terms.get('active') is not True
            or not missing_copay and (type(terms.get('copay_cents')) is not int
                or terms['copay_cents'] != 0 or not terms.get('copay_id'))
            or not terms.get('coinsurance_id') or terms.get('coinsurance_conflict_ids')
            or any(terms.get(key) for key in ('has_secondary', 'reported_secondary_payer', 'resolved_secondary',
                'excluded_service_evidence_ids', 'historical_only', 'unresolved_limit_ids', 'diagnosis_unverified_ids'))
            or terms.get('qmb_status') == 'protected'
            or terms.get('requires_review') and not terms.get('review_reasons')
            or (terms.get('coverage_evidence') or {}).get('status') not in {None, 'ACTIVE'}
            or any(terms.get(kind + '_signal') == 'required'
                   and ((terms.get('requirements') or {}).get(kind) or {}).get('cleared') is not True
                   or ((terms.get('requirements') or {}).get(kind) or {}).get('status') in {'pending', 'denied', 'expired'}
                   for kind in ('authorization', 'referral'))
            or line.get('conditions') or (line.get('rate_resolution') or {}).get('status') != 'RESOLVED'
            or type(line.get('allowed_cents')) is not int or not 0 < line['allowed_cents'] <= upper
            or type(line.get('units')) is not int or line['units'] < 1
            or type(line.get('unit_allowed_cents')) is not int
            or line['allowed_cents'] != line['unit_allowed_cents'] * line['units']
            or line.get('allowed_basis') not in _APPROVED_RATE_BASES or not line.get('rate_id') or not line.get('rate_source')
            or any(word in str(line['rate_source']).casefold() for word in ('unavailable', 'needed'))
            or rules.get('cost_share') not in {'payer_returned', 'coinsurance', 'cumulative'}
            or any(issue not in _FINANCIAL_ISSUES and not issue.startswith(prebooking_invariants._ARITHMETIC_REASONS)
                   for issue in line.get('issues') or [])):
        return None
    try:
        percentage = Decimal(str(terms.get('coinsurance_percent')))
    except InvalidOperation:
        return None
    if not percentage.is_finite() or not 0 <= percentage <= 100:
        return None
    cap = _nonbinding_oop(terms, upper)
    if cap is None:
        return None
    oop, cap_sources = cap
    # This is a hypothetical lower-bound input. All observed balances and
    # applicability evidence are kept in the source terms and proof.
    # As in price_lines, procedure workflow requirements are evaluated
    # separately from monetary arithmetic. Unknown signals remain in the
    # source evidence, and the caller still requires collection clearance.
    workflow_reasons = {'Confirm whether authorization applies to this service and, if required, that it is approved.',
                        "Confirm the plan's referral requirement and, if required, that a referral is on file."}
    reasons = [reason for reason in terms.get('review_reasons') or [] if reason not in workflow_reasons]
    projected = {**terms, 'deductible_applies': False, 'oop_remaining_cents': oop,
                 'oop_balance_scope': 'verified_nonbinding_visit_bound',
                 'review_reasons': reasons, 'requires_review': bool(reasons)}
    if missing_copay:
        rules = {**rules, 'cost_share': 'coinsurance'}
    proof = prebooking_invariants.collection_outcomes(projected, line, rules, coinsurance_only=missing_copay)
    if not proof or not proof['invariant'] or proof['bounded_missing_balances']:
        return None
    return {'amount_cents': proof['minimum_cents'], 'allowed_cents': line['allowed_cents'],
            'encounter_upper_cents': upper, 'oop_floor_cents': oop, 'percent': str(percentage),
            'rate_basis': proof['rate_basis'], 'rate_id': line['rate_id'],
            'authorization_signal': terms.get('authorization_signal'), 'referral_signal': terms.get('referral_signal'),
            'benefit_evidence_ids': list(dict.fromkeys(proof['benefit_evidence_ids'] + cap_sources))}


def percentage_reference_floor(price: dict) -> dict | None:
    """Sum proven percentage lower bounds for every planned line exactly once."""
    lines = price.get('lines') or []
    if (price.get('mode') != 'services' or not lines or price.get('complete')
            or price.get('service_issues') or price.get('conditional')):
        return None
    proofs = [line.get('arrival_percentage_floor') for line in lines]
    if not all(proofs) or len({line.get('id') for line in lines}) != len(lines):
        return None
    total = sum(proof['allowed_cents'] for proof in proofs)
    if any(proof['encounter_upper_cents'] < total or proof['oop_floor_cents'] < total for proof in proofs):
        return None
    amount = sum(proof['amount_cents'] for proof in proofs)
    if not 0 < amount <= total:
        return None
    return {'amount_cents': amount, 'allowed_cents': total, 'line_proofs': proofs,
            'benefit_evidence_ids': list(dict.fromkeys(source for proof in proofs for source in proof['benefit_evidence_ids']))}
