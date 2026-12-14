"""2026 FEP Blue Focus professional neurological-testing benefit."""

from decimal import Decimal, InvalidOperation

from app.insurance.identity import patient_plan_applies
from app.insurance.stedi_benefits.fields import _network_indicator, _procedure, _stedi_entries


SOURCE = {
    'label': '2026 FEP Blue Focus brochure, Section 5(a), Lab, X-ray and Other Diagnostic Tests',
    'url': 'https://www.fepblue.org/-/media/PDFs/Brochures/FEP-Blue-Focus-brochure-2026.pdf',
    'effective_from': '2026-01-01',
    'effective_to': '2026-12-31',
    'coinsurance_percent': '30',
}

_COST_SHARE_CONFLICTS = {
    'The insurer returned different coinsurance rows for this service. Their percentages or visit conditions differ, and the reply did not identify which one applies to this visit.',
    'Confirm which copay or coinsurance term applies, including any visit-count conditions.',
}


def _percent(row: dict) -> Decimal | None:
    value = row.get('benefitPercent')
    if value is None:
        value = row.get('percent')
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError):
        return None
    return parsed * 100 if 0 <= parsed <= 1 else parsed


def apply(terms: dict, case_benefits: dict, rules: dict, payload: dict | None,
          service_date: str, code: str) -> bool:
    """Resolve same-value STC 73 rows only for a bound Preferred FEP visit."""
    plan = case_benefits.get('plan_details') or {}
    if (code not in {'95908', '95886'} or not payload
            or not SOURCE['effective_from'] <= service_date <= SOURCE['effective_to']
            or plan.get('names') != ['FEP BLUE FOCUS']
            or str(plan.get('group_number') or '') not in {'131', '132', '133'}
            or not patient_plan_applies(case_benefits, case_benefits.get('identity'), service_date)
            or case_benefits.get('has_secondary') or case_benefits.get('network_conflict')
            or case_benefits.get('source_errors')
            or rules.get('place_of_service') != '11'
            or rules.get('fep_preferred_verified') is not True):
        return False
    rows = [row for row in _stedi_entries(payload)
            if ('73' in (row.get('serviceTypeCodes') or []) or _procedure(row) == code)
            and _network_indicator(row) in {'Y', 'YES', 'IN_NETWORK'}
            and row.get('code') in {'A', 'B'}]
    # An exact-CPT row or another percentage may supersede the brochure.
    if (any(_procedure(row) == code or row.get('code') == 'B' for row in rows)
            or not any(row.get('code') == 'A' for row in rows)
            or any(_percent(row) != Decimal('30') for row in rows)):
        return False
    if (terms.get('copay_cents') is not None
            or terms.get('deductible_remaining_cents') is None
            or terms.get('oop_remaining_cents') is None
            or terms.get('deductible_balance_scope') == 'family_fallback'
            or terms.get('oop_balance_scope') == 'family_fallback'):
        return False
    terms.update(coinsurance_percent='30', cost_share='coinsurance',
                 deductible_applies=True,
                 deductible_applicability='ALREADY_MET' if terms['deductible_remaining_cents'] == 0 else 'APPLIES',
                 published_diagnostic_rule=SOURCE)
    terms['review_reasons'] = [reason for reason in terms.get('review_reasons') or []
                               if reason not in _COST_SHARE_CONFLICTS]
    terms['requires_review'] = bool(terms['review_reasons'])
    terms['benefit_assumptions'] = [*(terms.get('benefit_assumptions') or []),
        '2026 FEP Blue Focus Preferred professional neurological testing uses a deductible followed by 30% coinsurance; the selected payer STC 73 rows agree on 30%.']
    return True
