"""Prove immaterial accumulator ambiguity using the existing cent calculator."""
from __future__ import annotations

from itertools import product

from app.insurance import commercial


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
