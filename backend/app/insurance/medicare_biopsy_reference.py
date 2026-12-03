"""Bounded CMS fee illustration for a provisional four-lesion punch biopsy visit."""

from collections import Counter

from app.insurance.identity import patient_plan_applies


# CMS RVU26D, Houston locality 18, non-QP physician, nonfacility POS 11,
# October–December 2026. These are public references, not clinic-approved
# historical fees or a promise that the scheduled codes will be payable.
_FEES = {'99214': 13741, '11104': 12195, '11105': 6115}
_SOURCE = 'https://www.cms.gov/medicare/payment/fee-schedules/physician/pfs-relative-value-files/rvu26d'


def quote(result: dict) -> dict | None:
    """Illustrate one base biopsy and three add-ons; E/M is conditional."""
    benefits = result.get('benefits') or {}
    identity = result.get('identity') or benefits.get('identity') or {}
    day = str(result.get('service_date') or '')[:10]
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    codes = result.get('codes') or []
    context = result.get('appointment_context') or {}
    if (not '2026-10-01' <= day <= '2026-12-31'
            or result.get('payment_mode') != 'insurance'
            or benefits.get('original_medicare') is not True
            or not patient_plan_applies(benefits, identity, day)
            or benefits.get('deductible_remaining_cents') != 0
            or str(benefits.get('coinsurance_percent')) not in {'20', '20.0'}
            or benefits.get('qmb_status') == 'protected'
            or (result.get('billing_protection') or {}).get('status') == 'qmb'
            or benefits.get('source_errors') or benefits.get('historical_only')
            or result.get('eligibility_failure')
            or context.get('place_of_service') != '11'
            or price.get('mode') != 'services'
            or len(lines) != 5 or len(codes) != 5
            or Counter(row.get('code') for row in lines) != Counter({'99214': 1, '11104': 2, '11105': 2})
            or Counter(row.get('code') for row in codes) != Counter({'99214': 1, '11104': 2, '11105': 2})
            or set(result.get('selected_ids') or []) != {row.get('id') for row in lines}
            or any(row.get('units') not in {None, 1} or row.get('modifiers')
                   or row.get('source') != 'eCW scheduled service' for row in codes)
            or any(row.get('units') not in {None, 1} or row.get('modifiers') for row in lines)):
        return None
    biopsy_allowed = _FEES['11104'] + 3 * _FEES['11105']
    with_em_allowed = biopsy_allowed + _FEES['99214']
    return {
        'basis': 'cms_q4_2026_houston_punch_biopsy', 'source_url': _SOURCE,
        'biopsy_allowed_cents': biopsy_allowed,
        'with_em_allowed_cents': with_em_allowed,
        'biopsy_share_cents': (biopsy_allowed + 2) // 5,
        'with_em_share_cents': (with_em_allowed + 2) // 5,
        'fee_99214_cents': _FEES['99214'],
        'fee_11104_cents': _FEES['11104'],
        'fee_11105_cents': _FEES['11105'],
        'collectable': False,
    }
