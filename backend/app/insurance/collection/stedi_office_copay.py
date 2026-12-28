"""NMCT provisional office copay from a patient-bound Stedi benefit row."""
from __future__ import annotations

import re
from datetime import date

from app.insurance import aetna_fees, insurance_product, nmct_visit_policy
from app.insurance.collection.requirements import requirement_blocker
from app.insurance.identity import patient_plan_applies, patient_plan_without_response_day
from app.insurance.network_participation import verified_out_of_network


_OFFICE_CODES = {str(code) for code in (*range(99202, 99206), *range(99212, 99216))}
_REQUIREMENT_REMINDERS = {
    'Confirm whether authorization applies to this service and, if required, that it is approved.',
    "Confirm the plan's referral requirement and, if required, that a referral is on file.",
}


def eligible(result: dict, review: dict | None = None) -> tuple[int, int, str] | None:
    """Return a provisional copay only from a scoped, sourced office benefit."""
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    identity = result.get('identity') or benefits.get('identity') or {}
    day = str(result.get('service_date') or '')
    returned = str((benefits.get('returned_service_dates') or {}).get('start') or '')
    coverage = benefits.get('coverage_evidence') or {}
    try:
        date.fromisoformat(returned)
    except ValueError:
        return None
    if (coverage.get('status') in {'INACTIVE', 'EXPIRED', 'FUTURE', 'CONFLICT'}
            or coverage.get('start') and coverage['start'] > day
            or coverage.get('end') and coverage['end'] < day):
        return None
    names = (((result.get('plan_details') or {}).get('stedi') or {}).get('names') or [])
    if (result.get('nmct_fixed_office_copay_advance_enabled') is not True
            or result.get('payment_mode') != 'insurance'
            or (result.get('billing_note') or {}).get('kind') == 'no_collection'
            or (result.get('collection_policy') or {}).get('mode') == 'defer_to_claim'
            or not (patient_plan_applies(benefits, identity, day)
                    or patient_plan_without_response_day(benefits, identity, day))
            or verified_out_of_network(benefits) or benefits.get('network_status') == 'out_of_network'
            or benefits.get('historical_only')
            or benefits.get('source_errors') or benefits.get('has_secondary')
            or benefits.get('network_conflict') or result.get('agreement_exclusion')
            or (result.get('network_evidence') or {}).get('decision') == 'conflicting_network_evidence'
            or (result.get('recovery') or {}).get('reason_code') in
               {'multiple_active_policies', 'same_policy_evidence_conflict'}
            or (result.get('card_check') or {}).get('status') in {'conflict', 'mismatch'}
            or (result.get('card_check') or {}).get('conflicts')
            or (result.get('card_check') or {}).get('independent_ecw_check') is True
            or result.get('refresh_requires_selection') is True
            or benefits.get('qmb_status') == 'protected'
            or (result.get('billing_protection') or {}).get('status') == 'qmb'
            or benefits.get('original_medicare') is True
            or insurance_product.is_medicare_advantage(names)
            or any(re.search(r'\bmedicare\b', str(name), re.I) for name in names)
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or price.get('mode') != 'services' or price.get('service_issues')
            or len(lines) != 1 or requirement_blocker(result) is not None):
        return None
    line = lines[0]
    selected = [code for code in result.get('codes') or []
                if code.get('id') == line.get('id') and code.get('code') == line.get('code')
                and code.get('units') == line.get('units') == 1]
    if (line.get('code') not in _OFFICE_CODES or line.get('units') != 1
            or line.get('modifiers') or any('date' not in str(value).lower()
                                                for value in line.get('conditions') or [])
            or len(selected) != 1
            or not (result.get('service_selection_status') == 'approved'
                    or selected[0].get('source') == 'eCW scheduled service'
                    or result.get('service_selection_status') == 'preview'
                    and len(result.get('codes') or []) == 1
                    and (result.get('service_plan') or {}).get('recommended_ids') == [line.get('id')])):
        return None
    terms = line.get('benefits') or {}
    copay = terms.get('copay_cents')
    if (terms.get('active') is not True or terms.get('network_status') == 'out_of_network'
            or terms.get('source_errors') or terms.get('coverage_status_conflict')
            or terms.get('coverage_dates_invalid') or terms.get('has_secondary')
            or type(copay) is not int or not 0 < copay <= 100_000
            or terms.get('copay_period') not in {'', 'VISIT', '27', 'DAY', '7', 'SERVICE', 'PROCEDURE'}
            or type(terms.get('oop_remaining_cents')) is not int
            or terms.get('oop_remaining_cents') <= 0):
        return None
    rows = [row for row in terms.get('reported_options') or benefits.get('reported_options') or []
            if row.get('id') == terms.get('copay_id') and row.get('kind') == 'copay']
    if len(rows) != 1:
        return None
    row = rows[0]
    note = str(row.get('payer_note') or '')
    # Aetna groups specialist and GYN visits on one POS 11 row. The separate
    # telemedicine row can carry the same amount and must stay out of scope.
    prospective = result.get('prebooking') is True
    aetna_specialist = (
        not prospective and aetna_fees.is_aetna_payer(str(result.get('payer') or ''))
        and identity.get('payer_self_subscriber') is True
        and row.get('coverage_level') == 'EMPLOYEE_ONLY'
        and row.get('places_of_service') == ['11']
        and not row.get('diagnosis_scoped') and not row.get('procedure_code')
        and re.search(r'\bSpecialist Visit or Evaluation\b', note, re.I)
        and not re.search(r'\b(?:telemedicine|telehealth|virtual|remote|primary care|pcp)\b', note, re.I))
    for reason in terms.get('review_reasons') or []:
        if aetna_specialist and reason in _REQUIREMENT_REMINDERS:
            continue
        if not any(word in str(reason).lower() for word in ('date', 'deductible', 'coinsurance')):
            return None
    umr_specialist_card = (result.get('umr_choice_plus_pricing') is True
        and (result.get('card_check') or {}).get('status') == 'payer_verified'
        and (result.get('card_check') or {}).get('card_specialist_copay_cents') == copay
        and re.fullmatch(r'\s*specialist\s*', note, re.I))
    if (row.get('amount_cents') != copay or row.get('service_type_code') != '98'
            or row.get('network') not in {'IN_NETWORK', 'Y'}
            or (str(row.get('coverage_level') or '').upper() not in {'INDIVIDUAL', 'IND'}
                and not aetna_specialist)
            or row.get('time_period') not in {'', 'VISIT', '27', 'DAY', '7', 'SERVICE', 'PROCEDURE'}
            or row.get('places_of_service') and '11' not in row['places_of_service']
            or not (re.search(r'\boffice\b', note, re.I) or umr_specialist_card or aetna_specialist)
            or not re.search(r'\b(?:specialist|primary care|pcp)\b', note, re.I)
                and not (prospective and re.fullmatch(r'(?:physician )?office visit(?: - professional)?', note, re.I))):
        return None
    caps = [copay]
    separate_copay_remaining = None
    if terms.get('separate_copay_limit') is True:
        separate_copay_remaining = terms.get('copay_remaining_cents')
        if type(separate_copay_remaining) is not int or separate_copay_remaining < 0:
            return None
        caps.append(separate_copay_remaining)
    for value in (terms.get('oop_remaining_cents'), benefits.get('oop_remaining_cents'),
                  line.get('allowed_cents')):
        if value is not None:
            if type(value) is not int or value < 0:
                return None
            caps.append(value)
    payments = (review or {}).get('payments') or {}
    paid = payments.get('amount_cents') if payments.get('reference') else 0
    prior_payment = (result.get('arrival_collection') or {}).get('payments_received_cents')
    if type(prior_payment) is int and prior_payment > 0 and not payments.get('reference'):
        return None
    if type(paid) is not int or paid < 0:
        return None
    return max(0, min(caps) - paid), copay, returned


def apply(result: dict, guidance: dict, review: dict | None = None) -> dict:
    if guidance.get('amount_cents') is not None:
        return guidance
    decision = eligible(result, review)
    if decision is None:
        return guidance
    amount, copay, returned = decision
    terms = result['price_range']['lines'][0]['benefits']
    copay_type = nmct_visit_policy.copay_type(terms, result['benefits']) or 'Office visit'
    return {**guidance, 'amount_cents': amount, 'status': 'estimated', 'basis': 'office_copay',
            'payer_reported_office_copay_cents': copay, 'payer_response_date': returned,
            'copay_type': copay_type,
            'unresolved_collection_reason': guidance.get('reason'),
            'collection_rule': {'mode': 'nmct_stedi_provisional_office_copay',
                                'reference': 'NMCT provisional office-copay collection from returned Stedi benefits'},
            'reason': (f'Collect the Stedi-reported {copay_type.lower()} copay as a provisional advance using the returned '
                       f'{returned} benefit date, capped by the remaining individual out-of-pocket balance '
                       'and less verified payments. Additional deductible or coinsurance may follow the claim. '
                       'Reconcile the processed claim and refund any excess.'),
            'patient_message': ('The clinic requests a provisional office copay from the payer benefit response '
                                f'dated {returned}; final responsibility follows the processed claim.')}


def potential(result: dict, review: dict | None = None) -> dict | None:
    """Show one sourced office copay and exact blockers without authorizing a charge."""
    if (result.get('nmct_fixed_office_copay_advance_enabled') is not True
            or result.get('payment_mode') != 'insurance'
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'):
        return None
    benefits = result.get('benefits') or {}
    lines = (result.get('price_range') or {}).get('lines') or []
    office = [line for line in lines if line.get('code') in _OFFICE_CODES and line.get('units') == 1
              and not line.get('modifiers')]
    if len(office) != 1:
        return None
    line = office[0]
    terms = line.get('benefits') or {}
    copay = terms.get('copay_cents')
    if type(copay) is not int or not 0 < copay <= 100_000:
        return None
    rows = [row for row in terms.get('reported_options') or benefits.get('reported_options') or []
            if row.get('id') == terms.get('copay_id') and row.get('kind') == 'copay']
    if len(rows) != 1:
        return None
    row = rows[0]
    note = str(row.get('payer_note') or '')
    prospective = result.get('prebooking') is True
    if (row.get('amount_cents') != copay or row.get('service_type_code') != '98'
            or row.get('network') not in {'IN_NETWORK', 'IN_AND_OUT_OF_NETWORK', 'Y'}
            or str(row.get('coverage_level') or '').upper() not in {'INDIVIDUAL', 'IND', 'EMPLOYEE_ONLY'}
            or row.get('time_period') not in ({'VISIT', '27', 'DAY', '7'} if prospective else {'VISIT', '27', '', None})
            or row.get('places_of_service') and '11' not in row['places_of_service']
            or not re.search(r'\b(?:office|visit)\b', note, re.I)
            or not re.search(r'\b(?:specialist|primary care|pcp)\b', note, re.I)
                and not (prospective and re.fullmatch(r'(?:physician )?office visit(?: - professional)?', note, re.I))):
        return None
    caps = [copay]
    separate_copay_remaining = None
    if terms.get('separate_copay_limit') is True:
        separate_copay_remaining = terms.get('copay_remaining_cents')
        if type(separate_copay_remaining) is not int or separate_copay_remaining < 0:
            return None
        caps.append(separate_copay_remaining)
    for value in (terms.get('oop_remaining_cents'), benefits.get('oop_remaining_cents'),
                  line.get('allowed_cents')):
        if value is not None:
            if type(value) is not int or value < 0:
                return None
            caps.append(value)
    payments = (review or {}).get('payments') or {}
    paid = payments.get('amount_cents') if payments.get('reference') else 0
    if type(paid) is not int or paid < 0:
        return None
    amount = max(0, min(caps) - paid)
    if amount == 0:
        return None
    issues = []
    nmct_visit = (result.get('nmct_fixed_office_copay_advance_enabled') is True
                  or (result.get('price_range') or {}).get('copay_application') == 'nmct_visit')
    if row.get('time_period') not in ({'', 'VISIT', '27', 'DAY', '7', 'SERVICE', 'PROCEDURE'}
                                      if nmct_visit else {'VISIT', '27'}):
        issues.append({'code': 'copay_period_unverified'})
    identity = result.get('identity') or benefits.get('identity') or {}
    for difference in [*(identity.get('differences') or []),
                       *(identity.get('policy_differences') or [])]:
        if (isinstance(difference, dict) and difference.get('field')
                and 'ecw' in difference and 'payer' in difference):
            issues.append({'code': 'identity_difference', 'field': difference['field'],
                           'ecw': str(difference['ecw']), 'payer': str(difference['payer'])})
    if identity.get('status') == 'review' and not any(
            issue['code'] == 'identity_difference' for issue in issues):
        issues.append({'code': 'patient_identity_unbound'})
    names = (((result.get('plan_details') or {}).get('stedi') or {}).get('names') or [])
    protection = result.get('billing_protection') or {}
    if benefits.get('qmb_status') == 'protected' or protection.get('status') == 'qmb':
        issues.append({'code': 'qmb_protected'})
    elif (benefits.get('original_medicare') is True
          or insurance_product.is_medicare_advantage(names)
          or any(re.search(r'\bmedicare\b', str(name), re.I) for name in names)) and not (
            protection.get('status') == 'not_qmb' and protection.get('reference')
            and protection.get('verified_at') and protection.get('identity_binding') == identity.get('binding')):
        issues.append({'code': 'medicare_protection_unknown'})
    selected = [code for code in result.get('codes') or []
                if code.get('id') == line.get('id') and code.get('code') == line.get('code')]
    confirmed = result.get('prebooking') is True and result.get('service_selection_status') == 'confirmed' and selected
    if (not confirmed and result.get('service_selection_status') != 'approved'
            and not any(code.get('source') == 'eCW scheduled service' for code in selected)):
        issues.append({'code': 'office_not_selected', 'office_code': line['code']})
    other = [item for item in lines if item is not line]
    other_codes = list(dict.fromkeys(str(item.get('code')) for item in other if item.get('code')))
    other_services = [{'code': str(item.get('code')),
                       'description': str(item.get('description') or item.get('label') or '')}
                      for item in other if item.get('code')]
    if (other and (result.get('price_range') or {}).get('service_issues')) or any(
            item.get('allowed_cents') is None or item.get('issues') for item in other):
        issues.append({'code': 'other_service_unpriced', 'codes': other_codes,
                       'services': other_services,
                       'selection_status': result.get('service_selection_status')})
    elif other:
        issues.append({'code': 'other_service_excluded', 'codes': other_codes,
                       'services': other_services,
                       'selection_status': result.get('service_selection_status')})
    for item in other:
        description = str(item.get('description') or item.get('label') or '')
        if item.get('code') == '70552' and re.search(r'\bwithout\s+contrast\b', description, re.I):
            issues.append({'code': 'mri_contrast_code_mismatch', 'reported_cpt': '70552',
                           'description': description, 'expected_code': '70551'})
    if benefits.get('active') is not True:
        issues.append({'code': 'coverage_not_active'})
    coverage = benefits.get('coverage_evidence') or {}
    if coverage.get('end') and str(coverage['end']) < str(result.get('service_date') or ''):
        issues.append({'code': 'coverage_ended_before_visit', 'end': str(coverage['end'])})
    if benefits.get('coverage_status_conflict') or benefits.get('coverage_dates_invalid'):
        issues.append({'code': 'coverage_conflict'})
    if benefits.get('network_status') == 'out_of_network' or verified_out_of_network(benefits):
        issues.append({'code': 'provider_out_of_network'})
    elif benefits.get('network_status') == 'unknown' and not any(
            issue['code'] == 'identity_difference' for issue in issues):
        issues.append({'code': 'network_tier_unknown'})
    if terms.get('deductible_applies') is True and terms.get('deductible_remaining_cents') != 0:
        issues.append({'code': 'office_deductible_unresolved'})
    if terms.get('coinsurance_percent') not in {None, '0', '0.0', '0.00'}:
        issues.append({'code': 'office_coinsurance_unresolved'})
    if terms.get('oop_remaining_cents') is None and benefits.get('oop_remaining_cents') is None:
        issues.append({'code': 'oop_remaining_unknown'})
    if benefits.get('has_secondary'):
        issues.append({'code': 'other_coverage'})
    if benefits.get('network_conflict') or (result.get('network_evidence') or {}).get('decision') == 'conflicting_network_evidence':
        issues.append({'code': 'network_conflict'})
    if benefits.get('source_errors') or terms.get('source_errors'):
        issues.append({'code': 'payer_source_error'})
    blocker = requirement_blocker(result)
    if blocker:
        issues.append({'code': 'adverse_requirement', 'detail': blocker[0]})
    if (result.get('billing_note') or {}).get('kind') == 'no_collection':
        issues.append({'code': 'clinic_no_collection_instruction'})
    oop_caps = [value for value in (terms.get('oop_remaining_cents'), benefits.get('oop_remaining_cents'))
                if type(value) is int]
    return {'amount_cents': amount, 'copay_cents': copay,
            'allowed_cents': line.get('allowed_cents'),
            'oop_remaining_cents': min(oop_caps) if oop_caps else None,
            'separate_copay_remaining_cents': separate_copay_remaining,
            'verified_payments_cents': paid, 'office_code': line['code'],
            'other_codes': other_codes, 'source': 'Stedi STC 98 specialist visit copay',
            'issues': issues}
