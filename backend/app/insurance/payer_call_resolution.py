"""Last-resort provider call plan for an unresolved insured visit, any payer."""

from __future__ import annotations

import re

from app.insurance import cigna_price_resolution

CIGNA_PROVIDER_URL = 'https://www.cigna.com/health-care-providers'
PHONE = re.compile(r'(?<!\d)(?:1[\s.-])?\(?([2-9]\d{2})\)?[\s.-]([2-9]\d{2})[\s.-](\d{4})(?!\d)')


def _research_phone(result: dict) -> dict | None:
    """Use only a single payer-matched provider number from clinic research."""
    referral = ((result.get('requirement_evidence') or {}).get('referral') or {})
    sources = referral.get('sources') or []
    if not any(row.get('source_type') in {'excel_research', 'bundled_research',
                                           'clinical_library_research'} for row in sources):
        return None
    found = {f'{m[1]}-{m[2]}-{m[3]}' for m in PHONE.finditer(str(referral.get('contact') or ''))}
    if len(found) != 1:
        return None
    return {'phone': found.pop(), 'source': 'clinic_payer_contact_research',
            'source_label': 'Clinic payer-contact workbook; verify against the member card'}


def _contact(result: dict) -> dict:
    card = result.get('card_check') or {}
    if (card.get('status') not in {'conflict', 'unverified', 'multiple_cards', 'unavailable'}
            and (match := PHONE.fullmatch(str(card.get('provider_service_phone') or '')))):
        return {'phone': f'{match[1]}-{match[2]}-{match[3]}',
                'source': 'patient_card', 'source_label': 'Patient-linked insurance card'}
    if re.search(r'\bcigna\b', str(result.get('payer') or ''), re.I):
        return {'phone': '800-882-4462', 'source': 'payer_official',
                'source_label': 'Cigna Provider Services', 'source_url': CIGNA_PROVIDER_URL}
    researched = _research_phone(result)
    if researched:
        return researched
    return {'phone': None, 'source': 'unavailable',
            'source_label': 'Use Provider Services on the member card; no verified number is available in this case'}


def build(result: dict) -> dict | None:
    """Explain the missing inputs without implying a collectible amount."""
    guidance = result.get('collection_guidance') or {}
    if (result.get('payment_mode') != 'insurance' or guidance.get('amount_cents') is not None
            or not result.get('payer')):
        return None
    codes = [str(row.get('code')) for row in result.get('codes') or [] if row.get('code')]
    recommended = (result.get('service_plan') or {}).get('recommended_ids') or []
    if not codes and len(recommended) == 1:
        codes = [str(recommended[0])]
    price = result.get('price_range') or {}
    benefits = result.get('benefits') or {}
    missing = []
    if not codes:
        missing.append('planned CPT')
    if result.get('service_selection_status') != 'approved':
        missing.append('clinician-approved coding')
    if benefits.get('network_status') != 'in_network':
        missing.append('provider network participation')
    if not price.get('complete'):
        missing.append('applicable clinic or payer CPT allowance')
    if benefits.get('copay_cents') is None and benefits.get('coinsurance_percent') is None:
        missing.append('visit-specific copay or coinsurance')
    if not missing:
        missing.append('applicable patient cost-share or collection policy')
    pos = str((result.get('appointment_context') or {}).get('place_of_service') or '')
    service = ', '.join(f'CPT {code}' for code in codes) or 'the clinician-approved planned CPT'
    setting = f'POS {pos}' if pos else 'the confirmed visit setting'
    questions = [
        f'Confirm active medical coverage, the exact product, and the provider network tier for {setting} on the visit date.',
        f'For {service}, confirm coverage, required modifiers, referral, and prior authorization in {setting}.',
        f'What is the contracted allowed amount for {service} with this rendering NPI, billing TIN, and setting?',
        'What copay, deductible applicability and remaining balance, coinsurance, and out-of-pocket limit apply to this service?',
        'Are other coverage or health-account payments expected, and what amount may the clinic collect at check-in?',
        'Provide a written member-specific cost estimate if available and a call reference number.',
    ]
    return {'payer': str(result['payer']), 'planned_cpts': codes, 'place_of_service': pos or None,
            'missing': missing, 'contact': _contact(result), 'questions': questions}


def attach(result: dict, practice_id: str | None) -> None:
    result['cigna_price_resolution'] = cigna_price_resolution.build(result, practice_id)
    result['payer_call_resolution'] = build(result)
