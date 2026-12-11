"""Keep combined individual zero rows separate from a positive family limit."""
from __future__ import annotations

from app.insurance.stedi_benefits.fields import _network_indicator, _stedi_cents


def combined_individual_zero_with_family_cap(
        oop: dict | None, annual_oop: dict | None, wanted: list[tuple[int, dict]],
        family_best: list[dict], family_oop_cents: int | None, relevant: list[dict],
        *, office: bool, office_cost_share: bool) -> tuple[bool, bool]:
    """Return the ambiguous-zero pattern and whether family evidence resolves it."""
    ambiguous = bool(
        oop and annual_oop and type(oop.get('plan_index')) is int
        and annual_oop.get('plan_index') == oop['plan_index']
        and _network_indicator(oop) in {'W', 'IN_AND_OUT_OF_NETWORK'}
        and _network_indicator(annual_oop) in {'W', 'IN_AND_OUT_OF_NETWORK'}
        and _stedi_cents(oop.get('benefitAmount')) == 0
        and _stedi_cents(annual_oop.get('benefitAmount')) == 0
        and family_oop_cents is not None and family_oop_cents > 0
        and any(row.get('plan_index') == oop['plan_index']
                and _network_indicator(row) in {'Y', 'IN_NETWORK'} for row in family_best)
        and not any(row.get('code') == 'G' and row.get('plan_index') == oop['plan_index']
                    and str(row.get('coverageLevel') or row.get('coverageLevelCode') or '').upper()
                        in {'INDIVIDUAL', 'IND'}
                    and _network_indicator(row) in {'Y', 'IN_NETWORK'} for _, row in wanted))
    reconciled = bool(ambiguous and office and office_cost_share and any(
        row.get('code') == 'G' and row.get('plan_index') == oop.get('plan_index')
        and str(row.get('coverageLevel') or row.get('coverageLevelCode') or '').upper() in {'FAMILY', 'FAM'}
        and _network_indicator(row) in {'Y', 'YES', 'IN_NETWORK'}
        and '30' in (row.get('serviceTypeCodes') or [])
        and str(row.get('timeQualifierCode') or row.get('timeQualifier') or '').upper()
            in {'23', 'CALENDAR_YEAR', '22', 'SERVICE_YEAR', 'CONTRACT'}
        and (_stedi_cents(row.get('benefitAmount')) or 0) >= family_oop_cents
        for row in relevant))
    return ambiguous, reconciled
