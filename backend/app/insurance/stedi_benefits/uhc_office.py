"""Interpret UHC's highest-tier annotations on otherwise identical office rows."""

from decimal import Decimal, InvalidOperation

from app.insurance.stedi_benefits.fields import (
    _benefit_notes, _network_indicator, _stedi_cents,
)


def highest_tier_duplicate(payload: dict, rows: list[dict]) -> bool:
    """A tier label alone does not change the reported copay or percentage."""
    return (str(payload.get('payerId') or '') in {'KMQTZ', '87726'}
            and all(_network_indicator(row) in {'Y', 'YES', 'IN_NETWORK'}
                    and [note.strip().upper() for note in _benefit_notes(row.get('messages'))]
                    in ([], ['HIGHEST BENEFIT']) for row in rows))


def zero_additional_office_limit(payload: dict, row: dict, *, office: bool,
                                 place_of_service: str | None,
                                 coinsurance: dict | None) -> bool:
    """Zero additional covered dollars is not a cap on a contracted office fee."""
    try:
        percent = Decimal(str((coinsurance or {}).get('percent') or '0'))
    except (InvalidOperation, ValueError):
        return False
    labels = _benefit_notes([row.get('messages'), row.get('additionalInformation')])
    return (percent.is_finite() and percent > 0 and office and place_of_service == '11'
            and str(payload.get('payerId') or '') in {'KMQTZ', '87726'}
            and row.get('code') == 'F' and row.get('serviceTypeCodes') == ['BY']
            and _network_indicator(row) in {'Y', 'YES', 'IN_NETWORK'}
            and _stedi_cents(row.get('benefitAmount')) == 0
            and not row.get('quantity')
            and all(label.strip().upper() in
                    {'HIGHEST BENEFIT', 'ADDITIONAL COVERED PER OCCURRENCE'}
                    for label in labels))
