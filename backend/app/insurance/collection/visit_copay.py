"""Clinic visit-time collection of a positive payer-reported visit copay."""
from __future__ import annotations

import re

from app.insurance import insurance_product, nmct_visit_policy
from app.insurance.benefit_review import selected_service_blocker
from app.insurance.collection.requirements import requirement_blocker
from app.insurance.identity import patient_benefits_bound
from app.insurance.network_participation import verified_in_network
from app.insurance.prebooking_evidence import ESTIMATION_REFERENCE_BASES


BASIS = 'visit_copay_advance'
_PERIODS = {'VISIT', '27', 'DAY', '7'}
_OFFICE_NOTE = re.compile(r'(?:office visit(?: copay)?(?: specialist| primary care)?|specialist(?: visit or evaluation| office visit)?|physician office visit|per visit|highest benefit)', re.I)


def quote(result: dict, review: dict | None = None, *, clinic_visit_rule: bool = False) -> dict | None:
    """Use one supported visit-level copay, independent of the proposed CPT prices."""
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    identity = result.get('identity') or benefits.get('identity') or {}
    coverage = benefits.get('coverage_evidence') or {}
    day = result.get('service_date') or ''
    card = result.get('card_check') or {}
    plan = (result.get('plan_details') or {}).get('stedi') or benefits.get('plan_details') or {}
    prospective = result.get('prebooking') is True
    periods = _PERIODS | {'', None} if prospective and clinic_visit_rule else _PERIODS
    if (result.get('payment_mode') != 'insurance'
            or result.get('nmct_fixed_office_copay_advance_enabled') is not True
            or not day or (not prospective and (not result.get('appointment_id')
                or result.get('eligibility_request_state') != 'complete'))
            or prospective and (result.get('service_selection_status') != 'confirmed'
                or len(lines) != 1 or not clinic_visit_rule and not (result.get('collection_policy') or {}).get('approved_at')
                or benefits.get('service_date_matches') is not True)
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or result.get('billing_note') or result.get('eligibility_failure')
            or (result.get('collection_policy') or {}).get('mode') == 'defer_to_claim'
            or benefits.get('active') is not True or benefits.get('service_date_matches') is False
            or not patient_benefits_bound(identity) or not verified_in_network(benefits)
            or coverage.get('status') in {'INACTIVE', 'EXPIRED', 'FUTURE', 'CONFLICT'}
            or coverage.get('start') and coverage['start'] > day
            or coverage.get('end') and coverage['end'] < day
            or any(benefits.get(key) for key in ('network_conflict', 'coverage_status_conflict',
                'coverage_dates_invalid', 'historical_only', 'source_errors', 'has_secondary',
                'original_medicare', 'oop_remaining_conflict_ids', 'separate_copay_limit'))
            or benefits.get('qmb_status') == 'protected'
            or (result.get('billing_protection') or {}).get('status') == 'qmb'
            or insurance_product.classify(plan.get('names')) != 'commercial'
            or plan.get('medicare_hmo_evidence') or plan.get('medicare_ppo_evidence')
            or card.get('conflicts') or card.get('status') in {'conflict', 'mismatch', 'multiple_cards'}
            or card.get('independent_ecw_check') or result.get('agreement_exclusion')
            or result.get('refresh_requires_selection') or price.get('service_issues')
            or (result.get('recovery') or {}).get('reason_code') in {'multiple_active_policies', 'same_policy_evidence_conflict'}
            or selected_service_blocker('in_network', identity, lines) or requirement_blocker(result)
            or any((line.get('benefits') or {}).get('source_errors') for line in lines)):
        return None

    # A selected service's own visit/day copay is already scope-resolved by
    # the calculator. If the proposed CPTs carry no positive copay, use the
    # separate physician-office benefit for the booked office encounter.
    selected = []
    for line in lines:
        terms = line.get('benefits') or {}
        value = terms.get('copay_cents')
        if (type(value) is int and value > 0 and terms.get('copay_period') in periods
                and terms.get('copay_id') and not terms.get('diagnosis_unverified_ids')
                and not terms.get('unresolved_limit_ids') and not terms.get('separate_copay_limit')
                and not line.get('conditions')):
            selected.extend(row for row in terms.get('reported_options') or []
                            if row.get('id') == terms['copay_id'] and row.get('amount_cents') == value)
    if prospective and not selected:
        return None
    rows = selected or [row for row in benefits.get('reported_options') or []
                       if row.get('kind') == 'copay' and row.get('service_type_code') == '98'
                       and not row.get('procedure_code')]
    applicable = [row for row in rows if row.get('kind') == 'copay'
                  and row.get('network') in {'IN_NETWORK', 'Y'}
                  and str(row.get('coverage_level') or '').upper() in {'INDIVIDUAL', 'IND', 'EMPLOYEE_ONLY'}
                  and row.get('time_period') in periods
                  and not row.get('diagnosis_scoped') and not row.get('quantity')
                  and (not row.get('places_of_service') or '11' in row['places_of_service'])
                  and row.get('plan_association') != 'supplementary']
    if not selected and any(row.get('effective_dates') or
            (str(row.get('payer_note') or '').strip() and not _OFFICE_NOTE.fullmatch(str(row['payer_note']).strip()))
            for row in applicable):
        return None
    amounts = {row.get('amount_cents') for row in applicable}
    if len(amounts) != 1:
        return None
    copay = amounts.pop()
    if type(copay) is not int or not 0 < copay <= 100_000:
        return None
    # A known remaining limit is needed even if the proposed procedure fee is missing.
    remaining = benefits.get('oop_remaining_cents')
    if prospective and remaining is None:
        remaining = lines[0]['benefits'].get('oop_remaining_cents')
    if type(remaining) is not int or remaining < 0:
        return None
    caps = [copay, remaining]
    if type(benefits.get('family_oop_remaining_cents')) is int:
        caps.append(benefits['family_oop_remaining_cents'])
    # A separately selected E/M charge can be capped by its verified allowance.
    for line in lines:
        terms = line.get('benefits') or {}
        if terms.get('copay_id') in {row.get('id') for row in applicable}:
            if type(terms.get('oop_remaining_cents')) is int:
                caps.append(terms['oop_remaining_cents'])
            if (type(line.get('allowed_cents')) is int
                    and not (prospective and line.get('allowed_basis') in ESTIMATION_REFERENCE_BASES)):
                caps.append(line['allowed_cents'])
    payments = (review or {}).get('payments') or {}
    paid = payments.get('amount_cents') if payments.get('reference') else (result.get('arrival_collection') or {}).get('payments_received_cents', 0)
    if paid is None:
        paid = 0
    if type(paid) is not int or paid < 0 or min(caps) < 0:
        return None
    labels = {nmct_visit_policy.copay_row_type(row) for row in applicable}
    return {'amount_cents': max(0, min(caps) - paid), 'copay_cents': copay,
            'copay_type': labels.pop() if len(labels) == 1 else 'Visit',
            'evidence_ids': sorted({row['id'] for row in applicable if row.get('id')}),
            'payments_cents': paid, 'scope': 'selected_service' if selected else 'office_encounter'}


def apply(result: dict, guidance: dict, review: dict | None) -> dict:
    if (guidance.get('integrity_error') or guidance.get('source_errors')
            or guidance.get('basis') in {'claim_after_service', 'qmb_protection', 'ecw_billing_note', 'out_of_pocket_limit'}):
        return guidance
    if result.get('prebooking'):
        return guidance
    decision = quote(result, review)
    if not decision or not decision['evidence_ids']:
        return guidance
    updated = {**guidance, 'amount_cents': decision['amount_cents'], 'status': 'estimated',
               'basis': BASIS, 'visit_copay_evidence': decision, 'copay_type': decision['copay_type'],
               'payer_reported_office_copay_cents': decision['copay_cents'],
               'collection_rule': {'mode': BASIS, 'reference': 'NMCT positive visit copay collection policy'},
               'reason': ('Collect the payer-reported visit copay once as a refundable advance, capped by '
                          'applicable remaining limits and reduced by recorded payments. The proposed CPT '
                          'cost sharing is calculated separately. Apply the advance to the processed claim and refund any excess.'),
               'patient_message': 'The visit copay is a provisional advance. Final responsibility follows the services actually performed and the processed claim.'}
    for key in ('policy_setup_required', 'positive_advance_policy_missing', 'range_min_cents', 'range_max_cents',
                'scope', 'office_only_line_id', 'office_visit_copay_advance', 'unresolved_service_issues'):
        updated.pop(key, None)
    return updated
