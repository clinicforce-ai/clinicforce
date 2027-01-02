"""Clinic visit-time collection of a positive payer-reported visit copay."""
from __future__ import annotations

import re

from app.insurance import insurance_product, nmct_visit_policy
from app.insurance.benefit_review import selected_service_blocker
from app.insurance.collection.requirements import requirement_blocker
from app.insurance.identity import patient_benefits_bound, patient_plan_applies
from app.insurance.provider_specialty import office_role
from app.insurance.network_participation import verified_in_network


BASIS = 'visit_copay_advance'
_PERIODS = {'VISIT', '27', 'DAY', '7'}
_OFFICE_NOTE = re.compile(r'(?:office visit(?: copay)?(?: specialist| primary care)?|specialist(?: visit or evaluation| office visit)?|physician office visit|per visit|highest benefit)', re.I)


def specialist_rows(result: dict, benefits: dict, plan: dict) -> list[dict]:
    """Aetna lists the office visit separately from imaging and lab services."""
    if (plan.get('names') != ['Aetna Choice POS II'] or not result.get('appointment_id')
            or not str(result.get('payer') or '').casefold().startswith('aetna')
            or office_role(((result.get('appointment_context') or {}).get('rendering_provider') or {}).get('roles') or []) == 'primary_care'):
        return []
    return [row for row in benefits.get('reported_options') or []
            if row.get('kind') == 'copay' and row.get('service_type_code') == '98'
            and row.get('network') in {'IN_NETWORK', 'Y'} and row.get('places_of_service') == ['11']
            and row.get('coverage_level') in {'FAMILY', 'INDIVIDUAL', 'EMPLOYEE_ONLY', 'IND'}
            and row.get('time_period') in _PERIODS | {'', None}
            and not row.get('procedure_code') and not row.get('diagnosis_scoped')
            and not row.get('effective_dates') and not row.get('quantity')
            and row.get('plan_association') != 'supplementary'
            and re.fullmatch(r'(?:All Other In-Network Providers )?(?:GYN Visit,COPAY INCLUDED IN OOP )?'
                             r'Specialist Visit or Evaluation(?:,COPAY INCLUDED IN OOP)?',
                             str(row.get('payer_note') or '').strip(), re.I)]


def _refundable_ma_office(result, review, benefits, lines, day, pos):
    """Use the same fixed-copay checks as pre-booking when the medical limit is absent."""
    from app.insurance import commercial, prebooking_copay

    if (not commercial.is_united_healthcare_payer(result)
            or result.get('nmct_fixed_office_copay_advance_enabled') is not True
            or not verified_in_network(benefits) or pos != '11' or len(lines) != 1
            or result.get('billing_note') or result.get('agreement_exclusion')
            or (result.get('collection_policy') or {}).get('mode') in {'disabled', 'defer_to_claim'}
            or result.get('price_range', {}).get('mode') != 'services'
            or result.get('selected_ids') != [lines[0].get('id')]
            or len(result.get('codes') or []) != 1
            or result['codes'][0].get('code') != lines[0].get('code')
            or result['codes'][0].get('id') != lines[0].get('id')
            or result['codes'][0].get('units') != 1
            or result.get('billing_protection', {}).get('verified_office_request_date') != day
            or benefits.get('oop_remaining_cents') is not None):
        return None
    line = lines[0]
    terms = line.get('benefits') or {}
    if (not str(line.get('code')).isdecimal() or not 99212 <= int(line['code']) <= 99215
            or prebooking_copay.scope(terms, line['code']) != 'specialist'
            or terms.get('deductible_applies') is not False or terms.get('has_secondary')
            or terms.get('oop_remaining_cents') is not None or terms.get('oop_annual_conflict_ids')
            or terms.get('copay_conflict_ids') or benefits.get('source_errors')
            or terms.get('source_errors') or requirement_blocker(result)):
        return None
    evidence = {**result, 'benefits': {**benefits, 'verified_office_request_date': day},
                'collection_policy': result.get('collection_policy') or {},
                'place_of_service': pos, 'allow_refundable_copay': True}
    decision = prebooking_copay.office_advance(evidence, review)
    if not decision or not decision.get('_refundable_copay'):
        return None
    return {'amount_cents': decision['amount_cents'], 'copay_cents': terms['copay_cents'],
            'copay_type': 'Specialist office visit', 'evidence_ids': [terms['copay_id']],
            'payments_cents': terms['copay_cents'] - decision['amount_cents'],
            'scope': 'refundable_ma_office'}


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
    product = insurance_product.classify(plan.get('names'), payer_id=(result.get('stedi_payer') or {}).get('id'))
    medicare = product.startswith('medicare_advantage_') or bool(
        plan.get('medicare_hmo_evidence') or plan.get('medicare_ppo_evidence'))
    proof = result.get('billing_protection') or {}
    cleared = (proof.get('status') == 'not_qmb' and proof.get('reference') and proof.get('verified_at')
               and identity.get('binding') and proof.get('identity_binding') == identity['binding']
               and proof.get('service_date') == day)
    pos = (result.get('appointment_context') or {}).get('place_of_service')
    periods = _PERIODS | {'', None} if prospective and clinic_visit_rule else _PERIODS
    if (result.get('payment_mode') != 'insurance'
            or prospective and result.get('nmct_fixed_office_copay_advance_enabled') is not True
            or not day or (not prospective and (not result.get('appointment_id')
                or result.get('eligibility_request_state') != 'complete'))
            or prospective and (result.get('service_selection_status') != 'confirmed'
                or len(lines) != 1 or not clinic_visit_rule and not (result.get('collection_policy') or {}).get('approved_at')
                or not patient_plan_applies(benefits, identity, day)
                   and not (clinic_visit_rule and benefits.get('verified_office_request_date') == day
                            and benefits.get('service_date_matches') is None))
            or prospective and pos != '11'
            or (result.get('billing_note') or {}).get('kind') == 'no_collection'
            or result.get('eligibility_failure')
            or (result.get('collection_policy') or {}).get('mode') == 'defer_to_claim'
            or benefits.get('active') is not True or benefits.get('service_date_matches') is False
            or not patient_benefits_bound(identity)
            or prospective and not verified_in_network(benefits)
            or coverage.get('status') in {'INACTIVE', 'EXPIRED', 'FUTURE', 'CONFLICT'}
            or coverage.get('start') and coverage['start'] > day
            or coverage.get('end') and coverage['end'] < day
            or any(benefits.get(key) for key in ('network_conflict', 'coverage_status_conflict',
                'coverage_dates_invalid', 'historical_only', 'has_secondary',
                'original_medicare', 'oop_remaining_conflict_ids'))
            or benefits.get('qmb_status') == 'protected'
            or any((line.get('benefits') or {}).get('qmb_status') == 'protected' for line in lines)
            or (result.get('billing_protection') or {}).get('status') == 'qmb'
            or not medicare and product != 'commercial'
            or benefits.get('medicare_part_b_secondary')
            or medicare and (prospective or not cleared
                             or benefits.get('oop_balance_scope') == 'family_fallback')
            or prospective and benefits.get('separate_copay_limit')
            or card.get('conflicts') or card.get('status') in {'conflict', 'mismatch', 'multiple_cards'}
            or card.get('independent_ecw_check') or result.get('refresh_requires_selection')
            or prospective and (result.get('agreement_exclusion') or not clinic_visit_rule and price.get('service_issues'))
            or (result.get('recovery') or {}).get('reason_code') in {'multiple_active_policies', 'same_policy_evidence_conflict'}
            or selected_service_blocker(benefits.get('network_status') or 'unknown', identity, lines)
            or prospective and (requirement_blocker(result) or benefits.get('source_errors')
                                or any((line.get('benefits') or {}).get('source_errors') for line in lines))):
        return None

    if medicare and not benefits.get('oop_id'):
        return _refundable_ma_office(result, review, benefits, lines, day, pos)

    # A selected service's own visit/day copay is already scope-resolved by
    # the calculator. If the proposed CPTs carry no positive copay, use the
    # separate physician-office benefit for the booked office encounter.
    selected = []
    for line in lines:
        terms = line.get('benefits') or {}
        value = terms.get('copay_cents')
        if type(value) is not int or value <= 0 or not terms.get('copay_id'):
            continue
        if (terms.get('copay_conflict_ids')
                or terms.get('oop_remaining_conflict_ids') or terms.get('oop_balance_scope') == 'family_fallback'
                or prospective and (terms.get('copay_period') not in periods or terms.get('diagnosis_unverified_ids')
                                    or terms.get('unresolved_limit_ids') or line.get('conditions'))):
            return None
        matches = [row for row in terms.get('reported_options') or benefits.get('reported_options') or []
                   if row.get('id') == terms['copay_id'] and row.get('kind') == 'copay'
                   and row.get('amount_cents') == value]
        if len(matches) != 1:
            return None
        selected.extend(matches)
    specialist = []
    if selected and not prospective:
        # The selected row already resolves the service, network and coverage level.
        # Unrelated benefit restrictions or an absent period cannot change its amount.
        applicable = selected
    else:
        if not verified_in_network(benefits) or pos != '11':
            return None
        if not selected:
            if prospective or any((line.get('benefits') or {}).get('copay_conflict_ids')
                                  or (line.get('benefits') or {}).get('unresolved_limit_ids')
                                  or (line.get('benefits') or {}).get('diagnosis_unverified_ids')
                                  for line in lines):
                return None
            specialist = specialist_rows(result, benefits, plan)
        rows = selected or specialist or [row for row in benefits.get('reported_options') or []
                                           if row.get('kind') == 'copay' and row.get('service_type_code') == '98'
                                           and not row.get('procedure_code')]
        if specialist:
            periods = periods | {'', None}
        applicable = [row for row in rows if row.get('kind') == 'copay'
                      and (row.get('network') in {'IN_NETWORK', 'Y'} or prospective and clinic_visit_rule
                           and row in selected and row.get('network') in {'IN_AND_OUT_OF_NETWORK', 'W'})
                      and (row.get('coverage_level') in {'INDIVIDUAL', 'IND', 'EMPLOYEE_ONLY'}
                           or row in specialist and row.get('coverage_level') == 'FAMILY')
                      and row.get('time_period') in periods
                      and not row.get('diagnosis_scoped') and not row.get('quantity')]
        if not selected and not specialist and any(row.get('effective_dates') or
                (str(row.get('payer_note') or '').strip() and not _OFFICE_NOTE.fullmatch(str(row['payer_note']).strip()))
                for row in applicable):
            return None
    if any(row.get('plan_association') == 'supplementary'
           or row.get('places_of_service') and pos not in row['places_of_service'] for row in applicable):
        return None
    amounts = {row.get('amount_cents') for row in applicable}
    if len(amounts) != 1:
        return None
    copay = amounts.pop()
    if type(copay) is not int or not 0 < copay <= 100_000:
        return None
    if specialist and (not benefits.get('oop_id')
            or benefits.get('oop_balance_scope') == 'family_fallback'):
        return None
    applicable_ids = {row.get('id') for row in applicable}
    balances = [benefits.get('oop_remaining_cents')]
    for line in lines:
        terms = line.get('benefits') or {}
        if terms.get('copay_id') in applicable_ids:
            balances.append(terms.get('oop_remaining_cents'))
    known = [balance for balance in balances if balance is not None]
    if not known or any(type(balance) is not int or balance < 0 for balance in known):
        return None
    payments = (review or {}).get('payments') or {}
    paid = payments.get('amount_cents') if payments.get('reference') else (result.get('arrival_collection') or {}).get('payments_received_cents', 0)
    if paid is None:
        paid = 0
    if type(paid) is not int or paid < 0:
        return None
    labels = {nmct_visit_policy.copay_row_type(row) for row in applicable}
    if pos in {'02', '10'} and labels == {'Specialist office visit'}:
        labels = {'Telehealth'}
    amount = min(copay, min(known)) if medicare else (0 if 0 in known else copay)
    return {'amount_cents': amount, 'copay_cents': copay,
            'copay_type': labels.pop() if len(labels) == 1 else 'Visit',
            'evidence_ids': sorted({row['id'] for row in applicable if row.get('id')}),
            'payments_cents': paid, 'scope': 'selected_service' if selected else 'office_encounter'}


def apply(result: dict, guidance: dict, review: dict | None) -> dict:
    if guidance.get('basis') in {'qmb_protection', 'ecw_billing_note', 'out_of_pocket_limit'}:
        return guidance
    if result.get('prebooking'):
        return guidance
    decision = quote(result, review)
    if not decision or not decision['evidence_ids']:
        return guidance
    updated = {**guidance, 'amount_cents': decision['amount_cents'], 'status': 'estimated',
               'basis': BASIS, 'visit_copay_evidence': decision, 'copay_type': decision['copay_type'],
               'payer_reported_office_copay_cents': decision['copay_cents'],
               'collection_rule': {'mode': BASIS, 'reference': 'Booked visit copay collection policy'},
               'reason': ('Collect the full payer-reported visit copay once as a refundable advance. The proposed CPT '
                          'cost sharing is calculated separately. Apply the advance to the processed claim and refund any excess.'),
               'patient_message': 'The visit copay is a provisional advance. Final responsibility follows the services actually performed and the processed claim.'}
    if decision['scope'] == 'refundable_ma_office':
        updated['reason'] = ('Collect the specialist copay once, less verified payments. The remaining medical '
                             'out-of-pocket balance is unknown. Reconcile after the claim and refund any excess.')
        if not decision['amount_cents']:
            updated.update(status='zero_advance', reason='The visit copay is already paid.')
    elif decision['amount_cents'] == 0:
        updated.update(status='zero_advance', reason='The remaining out-of-pocket balance is $0.',
                       patient_message='No payment is due at check-in.')
    elif decision['amount_cents'] < decision['copay_cents']:
        updated['reason'] = 'The remaining medical out-of-pocket limit caps the visit copay.'
    for key in ('source_errors', 'integrity_error', 'unresolved_collection_reason', 'potential_office_collection',
                'policy_setup_required', 'positive_advance_policy_missing', 'range_min_cents', 'range_max_cents',
                'scope', 'office_only_line_id', 'office_visit_copay_advance', 'unresolved_service_issues'):
        updated.pop(key, None)
    return updated
