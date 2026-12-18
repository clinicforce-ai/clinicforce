"""Prove immaterial accumulator ambiguity using the existing cent calculator."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from itertools import product

from app.insurance import commercial

# These reasons identify only financial alternatives evaluated below. An
# unfamiliar service condition or coverage concern can never become a price.
_ARITHMETIC_REASONS = ('Confirm the remaining individual deductible', 'Confirm whether the deductible applies',
    'Confirm the remaining individual out-of-pocket', 'Confirm whether the family or individual deductible',
    'Confirm whether the family or individual out of pocket', 'Confirm which family deductible rule',
    'Confirm which family out of pocket rule', 'Conflicting deductible applicability evidence',
    'Conflicting applicable deductible accumulator', 'Conflicting applicable out of pocket accumulator',
    'The payer returned conflicting remaining individual out-of-pocket', 'The payer returned a conflicting annual individual out-of-pocket')
_EXACT_RATE_BASES = {'clinic_contract', 'aetna_fee_schedule', 'payer_fee_schedule', 'medicare_fee_schedule', 'payer_out_of_network'}


def _candidates(terms, kind):
    scope = terms.get(f'{kind}_balance_scope')
    if scope not in {'family_rule_unverified', 'conflict'}:
        return []
    levels = ((terms.get('accumulator_evidence') or {}).get(kind) or {}).get(terms.get('network_status')) or {}
    # Use only known competing household levels and coherent returned balances.
    # An absent controlling household balance is not a zero or an unbounded cap.
    if scope == 'family_rule_unverified' and not {'individual', 'family'} <= levels.keys():
        return []
    values = set()
    for evidence in levels.values():
        remaining = evidence.get('remaining_cents')
        choices = [remaining] if type(remaining) is int and not evidence.get('conflict') else evidence.get('remaining_candidates_cents') or []
        if not choices or not all(type(value) is int and value >= 0 for value in choices):
            return []
        values.update(choices)
    return sorted(values)


def _balance_options(terms, kind, ceiling):
    candidates = _candidates(terms, kind)
    if candidates:
        return candidates, False
    balance = terms.get(f'{kind}_remaining_cents')
    if (type(balance) is int and balance >= 0
            and terms.get(f'{kind}_balance_scope') not in {'family_rule_unverified', 'conflict', 'family_fallback'}):
        return [balance], False
    # These are counterfactual mathematical bounds, not payer accumulator
    # facts. No balance larger than the selected allowed charge can alter it.
    return [0, ceiling], True


def collection_outcomes(terms: dict, line: dict, rules: dict) -> dict | None:
    """Evaluate one selected service's liability range without changing payer facts.

    Cost sharing with one ordinary OOP cap is monotone in the deductible and
    OOP balances for either calculation sequence. When a balance is entirely
    absent, testing the two monetary extrema therefore bounds every possible
    intermediate value. For separate copay caps require finite evidenced
    balances instead. Collection policy, billing protection, identity, and
    broader selected-service dependencies remain the caller's responsibility.
    """
    rate, units = line.get('unit_allowed_cents'), line.get('units')
    from app.insurance.prebooking_evidence import ESTIMATION_REFERENCE_BASES
    if (type(rate) is not int or rate < 0 or type(units) is not int or units < 1
            or rate * units > 100_000_000 or not line.get('rate_id')
            or line.get('allowed_basis') not in _EXACT_RATE_BASES | ESTIMATION_REFERENCE_BASES
            or terms.get('active') is not True or terms.get('network_conflict') or terms.get('coverage_dates_invalid')
            or terms.get('source_errors') or terms.get('coverage_status_conflict')
            or terms.get('service_date_matches') is False or terms.get('diagnosis_unverified_ids')
            or terms.get('unresolved_limit_ids') or terms.get('has_secondary')
            or terms.get('qmb_status') == 'protected'):
        return None
    reasons = terms.get('review_reasons') or []
    if terms.get('requires_review') and not reasons or any(not reason.startswith(_ARITHMETIC_REASONS) for reason in reasons):
        return None
    member_sources = [terms.get('copay_id'), terms.get('coinsurance_id')]
    document_sources = (terms.get('prospective_public_plan_rule') or {}).get('sources') or []
    if not all(member_sources) and not document_sources:
        return None
    copay = terms.get('copay_cents')
    try:
        percent = Decimal(str(terms.get('coinsurance_percent')))
        if not percent.is_finite() or not 0 <= percent <= 100:
            return None
    except InvalidOperation:
        return None
    # A returned zero is evidence; a missing charge component isn't.
    if type(copay) is not int or copay < 0:
        return None
    period = str(terms.get('copay_period') or '').upper()
    if copay and period not in {'VISIT', '27', 'DAY', '7', 'SERVICE', 'PROCEDURE'}:
        return None
    ceiling = rate * units
    deductibles, unknown_deductible = _balance_options(terms, 'deductible', ceiling)
    if terms.get('deductible_applies') is False:
        deductibles, unknown_deductible = [0], False
    elif terms.get('deductible_applies') is not True:
        deductibles = sorted(set(deductibles) | {0})
    oops, unknown_oop = _balance_options(terms, 'oop', ceiling)
    sequences = [terms.get('cost_share_sequence') or rules.get('cost_share_sequence')]
    if sequences[0] is None or terms.get('cost_share_sequence_conflict'):
        sequences = ['deductible_first', 'copay_first']
    cap = None
    if terms.get('separate_copay_limit'):
        cap = separate_cap(terms, ceiling)
        if (cap is None or unknown_deductible or unknown_oop
                or terms.get('copay_limit_relation') not in {'included', 'excluded'}):
            return None
    if len(deductibles) * len(oops) * len(sequences) > 128:
        return None
    outcomes = []
    for deductible, oop, sequence in product(deductibles, oops, sequences):
        projected = {**terms, 'requires_review': False, 'review_reasons': [],
                     'deductible_remaining_cents': deductible, 'deductible_applies': bool(deductible),
                     'oop_remaining_cents': oop,
                     'copay_cents': copay * units if period in {'SERVICE', 'PROCEDURE'} else copay}
        if cap is not None:
            projected['copay_remaining_cents'] = cap
        try:
            result = commercial.estimate([{'code': line['code'], 'units': units,
                'allowed_cents': rate, 'rate_id': line['rate_id'], 'allowed_source': line.get('allowed_basis')}],
                projected, {**rules, 'cost_share_sequence': sequence, 'allowed_basis': line.get('allowed_basis')})
        except commercial.CommercialError:
            return None
        outcomes.append((result['patient_cents'], result['charged_deductible_cents'],
                         result['charged_copay_cents'], result['charged_coinsurance_cents']))
    amounts = sorted({outcome[0] for outcome in outcomes})
    evidence = [*filter(None, member_sources), *(terms.get('deductible_applicability_ids') or []),
                *filter(None, (terms.get('deductible_id'), terms.get('oop_id')))]
    for kind in ('deductible', 'oop'):
        levels = ((terms.get('accumulator_evidence') or {}).get(kind) or {}).get(terms.get('network_status')) or {}
        for level in levels.values():
            evidence.extend(level.get('evidence_ids') or [])
    return {'minimum_cents': amounts[0], 'maximum_cents': amounts[-1], 'invariant': len(amounts) == 1,
            'components_invariant': len(set(outcomes)) == 1,
            'rate_basis': line.get('allowed_basis'), 'tested_outcomes_cents': amounts,
            'benefit_evidence_ids': list(dict.fromkeys(evidence)), 'document_sources': document_sources,
            'bounded_missing_balances': [kind for kind, unknown in
                                        (('deductible', unknown_deductible), ('oop', unknown_oop)) if unknown]}


def invariant_single_service(price: dict) -> dict | None:
    """Recover an exact amount for arrival from one invariant selected service.

    Do not complete the insured line or allocate uncertain components. The
    caller must independently establish collection authority and subtract
    verified payments. A reference estimate is ineligible for this exact-rate
    path. Multi-service shared accumulators require a complete visit proof.
    """
    lines = price.get('lines') or []
    if (price.get('mode') != 'services' or len(lines) != 1 or price.get('service_issues') or price.get('conditional')):
        return None
    line = lines[0]
    proof = line.get('arrival_cost_share_range') or {}
    amount = proof.get('minimum_cents')
    terms = line.get('benefits') or {}
    financial_errors = ('Payer did not confirm whether the office-visit copay is subject to the remaining deductible.',
                        'Remaining individual deductible and out-of-pocket values are required.',
                        'The applicable remaining out-of-pocket balance is required.')
    if (not proof.get('invariant') or type(amount) is not int or amount != proof.get('maximum_cents')
            or type(line.get('allowed_cents')) is not int or not 0 <= amount <= line['allowed_cents']
            or line.get('allowed_basis') not in _EXACT_RATE_BASES or proof.get('rate_basis') != line['allowed_basis']
            or (line.get('rate_resolution') or {}).get('status') != 'RESOLVED' or line.get('conditions')
            or terms.get('active') is not True or terms.get('network_status') not in {'in_network', 'out_of_network'}
            or (terms.get('coverage_evidence') or {}).get('status') not in {None, 'ACTIVE'}
            or any(not (issue.startswith(_ARITHMETIC_REASONS) or issue in financial_errors)
                   for issue in (line.get('issues') or []))):
        return None
    return {'amount_cents': amount, 'rate_basis': proof['rate_basis'], 'benefit_evidence_ids': proof['benefit_evidence_ids'],
            'document_sources': proof.get('document_sources') or [], 'components_invariant': proof['components_invariant']}


def prove(terms, line, rules, *, deductible_used=0, oop_used=0, copay_paid=0, service_copay=False, encounter_copay=False):
    """All candidate interpretations must have identical charged components.

    Comparing components also preserves subsequent shared accumulator consumption
    and the inputs to coordination-of-benefits calculation. No missing value is
    replaced with a fabricated accumulator. Unrelated coverage/pricing issues
    remain in the caller's review list.
    """
    if type(line.get('unit_allowed_cents')) is not int or not line.get('units') or terms.get('separate_copay_limit'):
        return {}, []
    candidates = {}
    reasons = []
    for kind, name in (('deductible', 'deductible'), ('oop', 'out of pocket')):
        choices = _candidates(terms, kind)
        if not choices or kind == 'deductible' and terms.get('deductible_applies') is not True:
            continue
        candidates[kind + '_remaining_cents'] = choices
        reasons.extend([f'Confirm whether the family or individual {name} controls this service.',
                        f'Conflicting applicable {name} accumulator evidence.'])
    if not candidates:
        return {}, []
    if max(1, len(candidates.get('deductible_remaining_cents', []))) * max(1, len(candidates.get('oop_remaining_cents', []))) > 64:
        return {}, []
    # All values in the finite candidate sets are tested; no min/max-only
    # inference about rounding, deductible/cost-share sequence or saturation.
    scenarios = []
    for values in product(*candidates.values()):
        override = dict(zip(candidates, values))
        projected = {**terms, **override, 'requires_review': False, 'review_reasons': []}
        for key, used in (('deductible_remaining_cents', deductible_used), ('oop_remaining_cents', oop_used)):
            if type(projected.get(key)) is int:
                projected[key] = max(0, projected[key] - used)
        if type(projected.get('copay_cents')) is int:
            if service_copay:
                projected['copay_cents'] *= line['units']
            elif encounter_copay:
                projected['copay_cents'] = max(0, projected['copay_cents'] - copay_paid)
        try:
            calculated = commercial.estimate([{'code': line['code'], 'units': line['units'],
                'allowed_cents': line['unit_allowed_cents'], 'rate_id': line.get('rate_id'),
                'allowed_source': line.get('allowed_basis')}], projected,
                {**rules, 'allowed_basis': line.get('allowed_basis')})
        except commercial.CommercialError:
            return {}, []
        amounts = tuple(calculated[key] for key in ('patient_cents', 'plan_cents',
            'charged_deductible_cents', 'charged_copay_cents', 'charged_coinsurance_cents'))
        scenarios.append((override, amounts))
    if not all(amounts == scenarios[0][1] for _, amounts in scenarios):
        return {}, []
    return scenarios[0][0], reasons


def encounter_upper(codes, rates):
    """Bound shared consumption by all possible allowed charges, including units."""
    total = 0
    for line in codes:
        amounts = [row['allowed_cents'] for row in rates if row.get('code') == line.get('code')
                   and type(row.get('allowed_cents')) is int]
        if not amounts or type(line.get('units')) is not int or line['units'] < 1:
            return 100_000_001  # Unknown rate cannot prove nonbinding balances.
        total += max(amounts) * line['units']
    return total


def separate_cap(terms, upper):
    individual, family = terms.get('copay_remaining_cents'), terms.get('copay_family_remaining_cents')
    if type(individual) is not int or not terms.get('copay_limit_ids'):
        return None
    household = (((terms.get('accumulator_evidence') or {}).get('oop') or {}).get(terms.get('network_status')) or {}).get('family')
    if household or terms.get('copay_family_limit_ids'):
        if type(family) is not int or individual != family and min(individual, family) < upper:
            return None
        return min(individual, family)
    return individual
