"""Prove immaterial accumulator ambiguity using the existing cent calculator."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from itertools import product
import re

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

def collection_outcomes(terms: dict, line: dict, rules: dict, *, coinsurance_only: bool = False) -> dict | None:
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
    if not all(member_sources) and not document_sources and not (
            coinsurance_only and terms.get('copay_cents') is None and not terms.get('copay_id')
            and terms.get('coinsurance_id') and rules.get('cost_share') == 'coinsurance'):
        return None
    copay = terms.get('copay_cents')
    try:
        percent = Decimal(str(terms.get('coinsurance_percent')))
        if not percent.is_finite() or not 0 <= percent <= 100:
            return None
    except InvalidOperation:
        return None
    # A missing copay may be omitted only in the separate coinsurance advance.
    if coinsurance_only and copay is None:
        copay = 0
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


def ordinary_office_scope_confirmed(payload: dict, rows: list[dict], applicable: list[dict],
                                    plans: set[int], pos: str) -> bool:
    """Active medical coverage and explicit ordinary office cost sharing can prove scope."""
    from app.insurance.stedi_benefits.fields import _benefit_notes, _network_indicator, _procedure, _stedi_cents, coverage_kind
    from app.insurance.stedi_benefits.accumulator_evidence import IN_NETWORK, OUT_OF_NETWORK

    if len(plans) != 1 or None in plans:
        return False
    medical_rows = [row for row in rows if '30' in (row.get('serviceTypeCodes') or [])
                    and coverage_kind(row, payload) == 'medical' and _network_indicator(row) not in OUT_OF_NETWORK]
    active_medical = {row.get('plan_index') for row in medical_rows
        if row.get('code') == '1' or row.get('code') == 'status' and str(row.get('status') or '').upper() in {'ACTIVE', 'ACTIVE_COVERAGE'}}
    if active_medical != plans or any(row.get('plan_index') in plans and (
            row.get('code') in {'6', '7', '8', 'I', 'Y'} or row.get('code') == 'status'
            and str(row.get('status') or '').upper() in {'INACTIVE', 'INACTIVE_COVERAGE', 'NON_COVERED', 'PENDING'})
            for row in medical_rows):
        return False
    role = re.compile(r'(?:(?:NON[ -]?)?TIER\s*[123]\s+|ANTHEM DIAMOND\s+)?(?:PROVIDER\s+)?(?:SPECIALIST|PCP|PRIMARY CARE PHYSICIAN|'
                      r'PHYSICIAN OFFICE VISIT (?:SPECIALIST|PCP)|SPECIALIST OFFICE VISIT)', re.I)
    copays = [row for row in applicable if row.get('code') == 'B' and _network_indicator(row) in IN_NETWORK]
    if not copays:
        # The member need not have a separately reported copay when the
        # ordinary office coinsurance row already establishes covered service
        # scope and the current medical ceiling is exhausted. The caller has
        # checked that ceiling independently; never invent a missing copay.
        shares = [row for row in applicable if row.get('code') == 'A' and _network_indicator(row) in IN_NETWORK]
        if not shares:
            return False
        ordinary = re.compile(r'(?:SPECIALIST(?: OFFICE VISIT| VISIT)?|PHYSICIAN OFFICE VISIT(?: SPECIALIST)?|'
                              r'OFFICE VISIT(?: - PROFESSIONAL)?|DIAGNOSTIC MEDICAL PROCEDURE - PROFESSIONAL)', re.I)
        for row in shares:
            notes = [label.strip() for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')])
                     for label in note.split(';') if label.strip()]
            places = {str(place.get('code')) for place in row.get('placesOfService') or [] if isinstance(place, dict)}
            try:
                percent = Decimal(str(row.get('percent', row.get('benefitPercent'))))
                valid = percent.is_finite() and 0 <= percent <= 100
            except (InvalidOperation, TypeError, ValueError):
                valid = False
            if (row.get('plan_index') not in plans or _procedure(row) or row.get('diagnosis') or row.get('quantity')
                    or places and places != {pos} or not valid or any(not ordinary.fullmatch(note) for note in notes)
                    or any('DIAGNOSTIC' in note.upper() for note in notes) and not any('OFFICE' in note.upper() for note in notes)
                    or str(row.get('authOrCertIndicator') or row.get('priorAuthIndicator') or '').upper()
                        not in {'', 'N', 'NO', 'NOT_REQUIRED', 'U', 'UNKNOWN'}):
                return False
        return True
    for row in copays:
        notes = _benefit_notes([row.get('messages'), row.get('additionalInformation')])
        places = {str(place.get('code')) for place in row.get('placesOfService') or [] if isinstance(place, dict)}
        if (row.get('plan_index') not in plans or _procedure(row) or row.get('diagnosis') or row.get('quantity')
                or places and places != {pos} or not notes or any(not role.fullmatch(note.strip()) for note in notes)
                or _stedi_cents(row.get('benefitAmount')) is None
                or str(row.get('timeQualifierCode') or row.get('timeQualifier') or '').upper() not in {'VISIT', 'DAY', '27', '7'}
                or str(row.get('authOrCertIndicator') or row.get('priorAuthIndicator') or '').upper()
                    not in {'', 'N', 'NO', 'NOT_REQUIRED', 'U', 'UNKNOWN'}):
            return False
    return True


def office_scope_floor(terms: dict, line: dict, payload: dict, day: str, rules: dict) -> dict | None:
    """Bound a single office visit across reported encounter and specialty scopes.

    Each candidate must independently report a fixed, per-visit cost share,
    zero applicable deductible and coinsurance, and sufficient ordinary medical
    OOP evidence. Nothing is inferred from a general deductible or a fee
    reference. The full amount is unknown if valid office scopes differ.
    """
    from app.insurance.provider_specialty import office_role
    from app.insurance.prebooking_cash import public_program_reported
    from app.insurance.stedi_benefits.accumulator_evidence import IN_NETWORK, LEVELS, SHARED, balance
    from app.insurance.stedi_benefits.fields import _benefit_notes, _network_indicator, _procedure, _stedi_cents
    from app.insurance.stedi_benefits.selection import select_benefit_rows
    from app.insurance.stedi_benefits.status import dated_rows

    code = line.get('code')
    if (not code or code not in {str(value) for value in (*range(99202, 99206), *range(99212, 99216))}
            or line.get('units') != 1 or line.get('modifiers') or line.get('conditions')
            or rules.get('place_of_service') != '11' or office_role(rules.get('provider_specialties') or []) != 'specialist'
            or terms.get('network_status') != 'in_network' or terms.get('active') is not True
            or terms.get('service_date_matches') is False or terms.get('coverage_dates_invalid')
            or terms.get('coverage_status_conflict') or terms.get('source_errors')
            or terms.get('diagnosis_unverified_ids') or terms.get('separate_copay_limit')
            or terms.get('has_secondary') or terms.get('historical_only') or terms.get('qmb_status') == 'protected'
            or payload.get('_prebooking_raw_conflicts') or payload.get('_prebooking_card_financial_conflict')
            or payload.get('_prebooking_additional_financial_conflict')
            or public_program_reported(payload, terms.get('plan_details') or {})):
        return None
    categories = {'98', 'BY', '96', 'BQ', '1'}
    selected = select_benefit_rows(payload, '98', True, procedure_code=code, office_visit=True,
        service_date=day, selected_ids=None, office_service_types=['BQ', '98', 'BY', '96', '1'],
        place_of_service='11', visit_context=rules.get('visit_context'), provider_npi=rules.get('provider_npi'),
        provider_specialties=rules.get('provider_specialties'))
    if selected.network_conflict or selected.diagnosis_unverified_ids:
        return None
    rows, invalid_dates = dated_rows(payload, selected.entries, day)
    if invalid_dates:
        return None
    def scopes(row):
        return set(row.get('serviceTypeCodes') or []) & categories
    def labels(row):
        return {note.strip().casefold() for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')])}
    def unqualified(row):
        return (not _procedure(row) and not row.get('diagnosis') and not row.get('quantity')
                and labels(row) <= {'specialist', 'specialist visit', 'physician office visit specialist',
                                    'specialist office visit', 'office visit', 'provider role other'}
                and str(row.get('authOrCertIndicator') or row.get('priorAuthIndicator') or '').upper()
                    in {'', 'N', 'NO', 'NOT_REQUIRED'})
    financial = [row for row in rows if row.get('code') in {'A', 'B'} and (scopes(row) or _procedure(row))]
    if not financial or any(not unqualified(row) or _network_indicator(row) not in IN_NETWORK | SHARED
            or LEVELS.get(str(row.get('coverageLevelCode') or row.get('coverageLevel') or '').upper()) not in {'individual', 'family'}
            for row in financial):
        return None
    if any(row.get('code') == 'B' and not scopes(row) and '30' in (row.get('serviceTypeCodes') or [])
            and _network_indicator(row) in IN_NETWORK | SHARED and _stedi_cents(row.get('benefitAmount')) != 0
            for row in rows):
        return None
    # A silent general medical schedule cannot override a narrower applicable
    # office encounter. Any exact CPT financial row, restriction, or unknown
    # scope remains the normal calculation/recovery path.
    categories = set().union(*(scopes(row) for row in financial))
    if not categories & {'98', 'BY', 'BQ'}:
        return None
    structured_plans = {row.get('plan_index') for row in financial if type(row.get('plan_index')) is int}
    if len(structured_plans) != 1 or any(row.get('plan_index') is None for row in financial):
        return None
    plan = next(iter(structured_plans))
    if any(row.get('plan_index') != plan and row.get('code') in {'status', '1'}
           and '30' in (row.get('serviceTypeCodes') or []) for row in rows):
        return None
    if any(row.get('code') in {'I', '6', '7', '8'} and (not row.get('serviceTypeCodes')
            or '30' in row['serviceTypeCodes'] or scopes(row) or _procedure(row)) for row in rows):
        return None
    if any(row.get('code') == 'F' and _network_indicator(row) in IN_NETWORK
            and (not row.get('serviceTypeCodes') or '30' in row['serviceTypeCodes'] or scopes(row))
            for row in rows):
        return None
    amounts, evidence_ids = [], []
    family = any(LEVELS.get(str(row.get('coverageLevelCode') or row.get('coverageLevel') or '').upper()) == 'family'
                 for row in rows if row.get('code') in {'C', 'G'} and row.get('plan_index') == plan)
    levels = ('individual', 'family') if family else ('individual',)
    def for_level(row, level):
        return LEVELS.get(str(row.get('coverageLevelCode') or row.get('coverageLevel') or '').upper()) == level
    def met_family():
        # A plan-wide exhausted family deductible applies even when the
        # individual limit is embedded. Require coherent calendar-year
        # evidence, no incompatible individual balance, and no narrower
        # applicable deductible, rather than interpreting missing as zero.
        general = [row for row in rows if row.get('code') == 'C' and row.get('plan_index') == plan
                   and '30' in (row.get('serviceTypeCodes') or []) and _network_indicator(row) in IN_NETWORK | SHARED]
        family_rows = [row for row in general if for_level(row, 'family')]
        if not family_rows or any(not unqualified(row) for row in general):
            return []
        exact = [row for row in family_rows if _network_indicator(row) in IN_NETWORK]
        annual = [row for row in family_rows if str(row.get('timeQualifierCode') or row.get('timeQualifier') or '').upper() in {'23', 'CALENDAR_YEAR'}]
        bound = balance(exact or family_rows)
        if bound['annual_cents'] is None and annual:
            bound = balance([*exact, *[row for row in annual if row not in exact]])
        if (bound['conflict'] or bound['remaining_cents'] != 0
                or type(bound['annual_cents']) is not int or bound['annual_cents'] <= 0
                or bound['annual_cents'] != bound['accumulated_cents']):
            return []
        individual = [row for row in general if for_level(row, 'individual')]
        if individual:
            individual_balance = balance(individual)
            if (individual_balance['conflict'] or individual_balance['remaining_cents'] != 0 and
                    individual_balance['annual_cents'] != 0):
                return []
        return bound['evidence_ids']
    for category in sorted(categories):
        benefits = [row for row in financial if category in scopes(row)]
        copays = [row for row in benefits if row.get('code') == 'B']
        coinsurance = [row for row in benefits if row.get('code') == 'A']
        # An explicitly shared financial term applies when the selected
        # provider tier has no more specific term.
        copays = [row for row in copays if _network_indicator(row) in IN_NETWORK] or copays
        coinsurance = [row for row in coinsurance if _network_indicator(row) in IN_NETWORK] or coinsurance
        values = {_stedi_cents(row.get('benefitAmount')) for row in copays}
        if (len(values) != 1 or None in values or not coinsurance
                or any(str(row.get('timeQualifierCode') or row.get('timeQualifier') or '').upper()
                       not in {'VISIT', '27', 'DAY', '7'} for row in copays)
                or any(str(row.get('percent', row.get('benefitPercent'))) not in {'0', '0.0', '0.00'} for row in coinsurance)):
            return None
        amount = next(iter(values))
        scoped_deductibles = [row for row in rows if row.get('code') == 'C' and category in scopes(row)
                              and row.get('plan_index') == plan and _network_indicator(row) in IN_NETWORK | SHARED]
        if not scoped_deductibles:
            # With no service-specific deductible, a reconciled exhausted
            # medical family deductible can prove a zero-cost visit.
            family_proof = met_family() if amount == 0 else []
            if not family_proof:
                return None
            evidence_ids.extend(family_proof)
        else:
            for level in levels:
                deductible = [row for row in scoped_deductibles if for_level(row, level)]
                deductible = [row for row in deductible if _network_indicator(row) in IN_NETWORK] or deductible
                ded = balance(deductible)
                # A scoped annual deductible of zero means that service
                # has no deductible. It does not require a fabricated
                # remaining value, but a contrary returned value blocks.
                if (not deductible or any(not unqualified(row) for row in deductible) or ded['conflict']
                        or ded['annual_cents'] != 0 or ded['remaining_cents'] not in {None, 0}):
                    return None
                evidence_ids.extend(ded['evidence_ids'])
        amounts.append(amount)
        evidence_ids.extend(row['evidence_path'] for row in benefits)
    # A zero-cost service cannot incur a deductible, coinsurance or copay.
    # Positive alternatives need both potentially controlling household caps.
    if max(amounts):
        if min(amounts) <= 0:
            return None
        for level in levels:
            oop = [row for row in rows if row.get('code') == 'G' and '30' in (row.get('serviceTypeCodes') or [])
                and row.get('plan_index') == plan and _network_indicator(row) in IN_NETWORK
                and LEVELS.get(str(row.get('coverageLevelCode') or row.get('coverageLevel') or '').upper()) == level]
            cap = balance(oop)
            if (not oop or any(not unqualified(row) for row in oop) or cap['conflict']
                    or type(cap['remaining_cents']) is not int or cap['remaining_cents'] < max(amounts)):
                return None
            shared_oop = [row for row in rows if row.get('code') == 'G'
                          and '30' in (row.get('serviceTypeCodes') or []) and row.get('plan_index') == plan
                          and _network_indicator(row) in SHARED and for_level(row, level)]
            if shared_oop:
                shared_balance = balance(shared_oop)
                shared_remaining = shared_balance['remaining_cents']
                if (shared_balance['conflict'] or type(shared_remaining) is int and shared_remaining < max(amounts)
                        or shared_remaining is None and shared_balance['annual_cents'] not in {None, 0}):
                    return None
                if type(shared_remaining) is int:
                    evidence_ids.extend(shared_balance['evidence_ids'])
            evidence_ids.extend(cap['evidence_ids'])
    # Check an actual applicable allowance if known. A fixed copay can be
    # collected independently when the allowance is unavailable.
    allowance = line.get('allowed_cents')
    if line.get('allowed_basis') in _EXACT_RATE_BASES:
        if type(allowance) is not int or allowance < max(amounts):
            return None
        for amount in amounts:
            try:
                calculated = commercial.estimate([{'code': code, 'units': 1, 'allowed_cents': allowance,
                                                   'rate_id': line.get('rate_id')}],
                    {'active': True, 'coverage_level': 'individual', 'network_status': 'in_network',
                     'copay_cents': amount, 'coinsurance_percent': 0, 'deductible_applies': False,
                     'deductible_remaining_cents': 0,
                     # We proved every applicable remaining balance permits the
                     # largest candidate; this is a calculation bound.
                     'oop_remaining_cents': max(amounts)}, {'cost_share': 'payer_returned'})
            except commercial.CommercialError:
                return None
            if calculated['patient_cents'] != amount:
                return None
    return {'minimum_cents': min(amounts), 'maximum_cents': max(amounts),
            'benefit_evidence_ids': list(dict.fromkeys(evidence_ids)),
            'service_categories': sorted(categories), 'plan_index': plan}
