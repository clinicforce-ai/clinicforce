"""Collect nothing now when a member's individual OOP balance is exhausted."""

from datetime import date, timedelta

from app.insurance.identity import patient_benefits_bound
from app.insurance.network_participation import verified_in_network
from app.insurance import aetna_fees
from app.insurance.collection import visit_copay


def _aetna_prior_day(result: dict, benefits: dict, names: list[str], lines: list[dict]) -> bool:
    """Use the prior-day response only to defer collection on a booked visit."""
    dates = benefits.get('returned_service_dates') or {}
    if (names != ['Aetna Choice POS II'] or not aetna_fees.is_aetna_payer(str(result.get('payer') or ''))
            or not result.get('appointment_id') or result.get('eligibility_request_state') != 'complete'
            or result.get('prebooking') or result.get('payment_mode') != 'insurance'
            or result.get('nmct_fixed_office_copay_advance_enabled') is not True
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or not verified_in_network(benefits) or dates.get('end') or benefits.get('has_secondary')
            or not lines or any((line.get('benefits') or {}).get('active') is not True
                                or (line.get('benefits') or {}).get('source_errors') for line in lines)
            or (result.get('card_check') or {}).get('conflicts') or result.get('billing_note')
            or (result.get('recovery') or {}).get('reason_code') in {'multiple_active_policies', 'same_policy_evidence_conflict'}):
        return False
    try:
        return date.fromisoformat(result['service_date']) - date.fromisoformat(dates['start']) == timedelta(days=1)
    except (KeyError, TypeError, ValueError):
        return False


def apply(result: dict, guidance: dict, lines: list[dict], planning: dict) -> bool:
    benefits = result.get('benefits') or {}
    identity = result.get('identity') or benefits.get('identity') or {}
    names = (((result.get('plan_details') or {}).get('stedi') or {}).get('names') or [])
    selected = result.get('codes') or []
    esa_office_date_exception = (
        benefits.get('service_date_matches') is False
        and aetna_fees.is_aetna_payer(str(result.get('payer') or ''))
        and len(names) == 1 and isinstance(names[0], str)
        and (benefits.get('plan_details') or {}).get('names') == names
        and ''.join(char for char in names[0].casefold() if char.isalnum())
            in {'medicarev01esappoplan', 'aetnamedicarev01esappoplan'}
        and (result.get('appointment_context') or {}).get('place_of_service') == '11'
        and len(selected) == 1 and selected[0].get('code') in
            {str(code) for code in (*range(99202, 99206), *range(99212, 99216))}
        and selected[0].get('units') == 1 and not selected[0].get('modifiers')
        and benefits.get('network_status') in {'unknown', 'in_network'}
        and not benefits.get('network_conflict') and not benefits.get('separate_copay_limit'))
    if not (type(benefits.get('oop_remaining_cents')) is int
            and benefits['oop_remaining_cents'] == 0 and benefits.get('oop_id')
            and benefits.get('active') is True
            and benefits.get('oop_balance_scope') != 'family_fallback'
            and not benefits.get('separate_copay_limit')
            and (esa_office_date_exception or _aetna_prior_day(result, benefits, names, lines)
                 or benefits.get('service_date_matches') is not False
                 and (benefits.get('service_date_matches') is True
                      or not benefits.get('returned_service_dates')))
            and patient_benefits_bound(identity) and not benefits.get('historical_only')
            and not benefits.get('coverage_status_conflict')
            and not benefits.get('coverage_dates_invalid')
            and not benefits.get('oop_remaining_conflict_ids')
            and not benefits.get('oop_medical_candidate_ids')
            and not benefits.get('source_errors')
            and result.get('refresh_requires_selection') is not True):
        return False
    price = result.get('price_range') or {}
    priced_zero = (planning.get('basis') == 'out_of_pocket_limit'
                   and verified_in_network(benefits) and not price.get('service_issues'))
    guidance.update(amount_cents=0, status='zero_advance',
        basis='out_of_pocket_limit' if priced_zero else 'claim_after_service',
        reason='The payer reports $0 remaining on the individual out-of-pocket limit. Collect $0 at this visit; final responsibility follows the processed claim.',
        patient_message='No payment is requested at arrival. Final responsibility follows the processed insurance claim.',
        collection_rule={'mode': 'individual_oop_zero_deferral', 'reference': benefits['oop_id']})
    # Keep the office benefit visible even when no procedure copay was returned.
    if verified_in_network(benefits) and result.get('eligibility_request_state') == 'complete':
        plan = (result.get('plan_details') or {}).get('stedi') or {}
        office = visit_copay.specialist_rows(result, benefits, plan)
        if len(office) == 1 and type(office[0].get('amount_cents')) is int and office[0]['amount_cents'] > 0:
            guidance['payer_reported_office_copay_cents'] = office[0]['amount_cents']
    guidance['services'] = [{
        'id': line.get('id'), 'code': line.get('code'),
        'benefit': line.get('benefit_basis') or 'Applicable service benefits',
        'benefit_source': line.get('benefit_source') or result.get('benefit_source'),
        'patient_cents': 0 if priced_zero else None,
        'oop_remaining_cents': (line.get('benefits') or {}).get('oop_remaining_cents'),
        'copay_cents': (line.get('benefits') or {}).get('copay_cents'),
        'coinsurance_percent': (line.get('benefits') or {}).get('coinsurance_percent'),
        'deductible_remaining_cents': (line.get('benefits') or {}).get('deductible_remaining_cents'),
        'deductible_annual_cents': (line.get('benefits') or {}).get('deductible_annual_cents'),
        'deductible_applicability': (line.get('benefits') or {}).get('deductible_applicability', 'UNKNOWN'),
        'selected_benefit_ids': list(dict.fromkeys([
            *((line.get('benefits') or {}).get('selected_benefit_ids') or []),
            *((line.get('benefits') or {}).get(key) for key in ('deductible_id', 'oop_id')
              if (line.get('benefits') or {}).get(key)),
        ])),
    } for line in lines]
    return True
