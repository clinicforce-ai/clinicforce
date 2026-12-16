"""Explain an unresolved Cigna video visit using current clinic price sources."""

from __future__ import annotations

import re

from app.insurance import commercial, commercial_store, practice_prices

PROVIDER_PHONE = '800-882-4462'
PROVIDER_SOURCE = 'https://www.cigna.com/health-care-providers'


def _one_rate(rows: list[dict], code: str, field: str) -> tuple[int | None, bool]:
    values = {row.get(field) for row in rows if row.get('code') == code
              and not row.get('modifier') and type(row.get(field)) is int and row[field] > 0}
    return (next(iter(values)), False) if len(values) == 1 else (None, len(values) > 1)


def _planned_code(result: dict) -> str | None:
    selected = [row for row in result.get('codes') or [] if row.get('units') == 1
                and not row.get('modifiers')]
    if len(selected) == 1:
        return str(selected[0].get('code') or '')
    recommended = set((result.get('service_plan') or {}).get('recommended_ids') or [])
    candidates = [row for row in result.get('available_codes') or []
                  if row.get('id') in recommended and row.get('units') in {None, 1}
                  and not row.get('modifiers')]
    return str(candidates[0].get('code') or '') if len(candidates) == 1 else None


def build(result: dict, practice_id: str | None) -> dict | None:
    """Keep clinic references separate from an insured amount to collect."""
    guidance = result.get('collection_guidance') or {}
    if (not practice_id or result.get('payment_mode') != 'insurance'
            or not re.search(r'\bcigna\b', str(result.get('payer') or ''), re.I)
            or str((result.get('appointment_context') or {}).get('place_of_service') or '') != '10'
            or (result.get('benefits') or {}).get('active') is not True
            or (guidance.get('amount_cents') is not None
                and guidance.get('basis') != 'claim_after_service')):
        return None
    day = str(result.get('service_date') or '')[:10]
    code = _planned_code(result)
    if not day:
        return None
    missing = []
    if not code:
        missing.append('PLANNED_CPT_MISSING')
    if result.get('service_selection_status') != 'approved':
        missing.append('PLANNED_CPT_PROVISIONAL')
    if (result.get('benefits') or {}).get('network_status') != 'in_network':
        missing.append('PROVIDER_NETWORK_UNVERIFIED')
    priced_lines = [line for line in (result.get('price_range') or {}).get('lines') or []
                    if line.get('code') == code and line.get('allowed_basis') == 'payer_fee_schedule'
                    and type(line.get('allowed_cents')) is int and line['allowed_cents'] > 0]
    category_fee = priced_lines[0]['allowed_cents'] if len(priced_lines) == 1 else None
    video_rate = office_rate = cash_rate = None
    if code:
        request = [{'code': code, 'units': 1, 'modifiers': []}]
        try:
            video_rate, conflict = _one_rate(commercial_store.cigna_clinic_rates(
                practice_id, day, '10', request), code, 'allowed_cents')
            if conflict:
                missing.append('POS10_RATE_CONFLICT')
            office_rate, conflict = _one_rate(commercial_store.cigna_clinic_rates(
                practice_id, day, '11', request), code, 'allowed_cents')
            if conflict:
                missing.append('POS11_REFERENCE_CONFLICT')
        except commercial.CommercialError:
            missing.append('CLINIC_RATE_CONFLICT')
        except Exception:
            missing.append('CLINIC_RATE_LOOKUP_FAILED')
        try:
            schedule = practice_prices.current(practice_id, day)
            rows = [row for row in (schedule or {}).get('rows') or []
                    if row.get('price_kind', 'per_unit') == 'per_unit'
                    and not re.search(r'\b(?:in.person|office.only|exclude.*telehealth)\b',
                                      str(row.get('scope_note') or ''), re.I)]
            cash_rate, conflict = _one_rate(rows, code, 'cash_cents')
            if conflict:
                missing.append('CASH_PRICE_CONFLICT')
        except commercial.CommercialError:
            missing.append('CASH_PRICE_CONFLICT')
        except Exception:
            missing.append('CASH_PRICE_LOOKUP_FAILED')
    if video_rate is None and 'POS10_RATE_CONFLICT' not in missing:
        missing.append('POS10_RATE_MISSING')
    if cash_rate is None and not any(x.startswith('CASH_PRICE_') for x in missing):
        missing.append('CASH_PRICE_MISSING')
    missing.append('VISIT_COST_SHARE_MISSING')
    return {
        'planned_cpt': code, 'telehealth_rate_cents': video_rate,
        'payer_category_fee_cents': category_fee,
        'office_reference_cents': office_rate, 'cash_reference_cents': cash_rate,
        'cash_setting_confirmed': False,
        'missing': missing,
        'contact': {'phone': PROVIDER_PHONE, 'source_url': PROVIDER_SOURCE,
                    'questions': [
                        'Confirm active medical coverage and the exact plan product for the visit date.',
                        'Confirm the rendering provider NPI and billing TIN are in network for this product and home video POS 10.',
                        'Confirm coverage, required modifier, referral and prior authorization for the planned CPT at POS 10.',
                        'Give the POS 10 allowed amount and applicable office or telehealth copay for this provider.',
                        'Does the individual or family deductible apply to this CPT, and what balance remains?',
                        'What coinsurance and out-of-pocket limit apply after the deductible?',
                        'Is there an HRA or other account payment, and what amount may be collected at check-in?',
                        'Provide a cost-of-care estimate or Explanation of Estimate and a call reference number.',
                    ]},
    }
