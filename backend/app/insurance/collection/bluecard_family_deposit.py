"""Clinic-approved refundable deposit for a tightly scoped BlueCard office visit."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from app.insurance.identity import patient_benefits_bound
from app.insurance.benefit_review import selected_service_blocker
from app.insurance.collection.requirements import requirement_blocker
from app.insurance.network_participation import verified_in_network
from app.insurance.insurance_product import classify


def quote_scoped_fee(result: dict, review: dict | None = None) -> dict | None:
    """Price a refundable office advance from explicit same-plan family evidence."""
    benefits = result.get('benefits') or {}
    identity = result.get('identity') or benefits.get('identity') or {}
    plan = ((result.get('plan_details') or {}).get('stedi') or {})
    verifier = plan.get('verification_payer') or {}
    policy = result.get('collection_policy') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    codes = result.get('codes') or []
    card = result.get('card_check') or {}
    if (result.get('payment_mode') != 'insurance' or not result.get('appointment_id')
            or result.get('eligibility_request_state') != 'complete'
            or result.get('ecw_active_coverage_count') != 1 or result.get('reference_benefits')
            or (result.get('stedi_payer') or {}).get('id') != 'QDTRP'
            or not verifier.get('payer_id') or verifier['payer_id'] == 'QDTRP' or not verifier.get('evidence_path')
            or classify(plan.get('names')) != 'commercial'
            or (result.get('network_evidence') or {}).get('product_network_source') != 'signed_bluecard_agreement'
            or not patient_benefits_bound(identity) or not verified_in_network(benefits)
            or benefits.get('active') is not True or benefits.get('service_date_matches') is not True
            or any(benefits.get(key) for key in ('source_errors', 'historical_only', 'has_secondary',
                'network_conflict', 'coverage_status_conflict', 'coverage_dates_invalid', 'unresolved_limit_ids'))
            or benefits.get('qmb_status') == 'protected' or (result.get('billing_protection') or {}).get('status') == 'qmb'
            or card.get('status') in {'conflict', 'multiple_cards', 'mismatch'} or card.get('independent_ecw_check')
            or result.get('refresh_requires_selection') or result.get('billing_note')
            or (result.get('recovery') or {}).get('reason_code') in {'multiple_active_policies', 'same_policy_evidence_conflict'}
            or policy.get('mode') != 'collect_supported_advance' or policy.get('allow_bluecard_office_refundable_deposit') is not True
            or not all(policy.get(key) for key in ('approved_by', 'approved_at', 'reference'))
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or price.get('mode') != 'services' or price.get('service_issues') or len(lines) != 1 or len(codes) != 1
            or requirement_blocker(result) or selected_service_blocker('in_network', identity, lines)):
        return None
    line, code = lines[0], codes[0]
    terms = line.get('benefits') or {}
    fee = line.get('allowed_cents')
    if (line.get('id') != code.get('id') or result.get('selected_ids') != [line.get('id')]
            or line.get('code') != code.get('code')
            or line.get('code') not in {'99202', '99203', '99204', '99205', '99212', '99213', '99214', '99215'}
            or line.get('units') != 1 or code.get('units') != 1 or line.get('modifiers') or code.get('modifiers')
            or line.get('conditions') or line.get('allowed_basis') != 'bcbstx_rate_fallback'
            or (line.get('rate_resolution') or {}).get('status') != 'RESOLVED'
            or (line.get('rate_resolution') or {}).get('provider_network_verified') is not True
            or not str(line.get('rate_source') or '').startswith('library:')
            or type(fee) is not int or fee <= 0 or terms.get('active') is not True
            or any(terms.get(key) for key in ('source_errors', 'unresolved_limit_ids', 'diagnosis_unverified_ids',
                'separate_copay_limit', 'deductible_waiver_ids', 'deductible_remaining_conflict_ids', 'oop_remaining_conflict_ids'))
            or terms.get('copay_cents') != 0 or terms.get('deductible_applies') is not True
            or terms.get('deductible_balance_scope') != 'family_fallback'
            or terms.get('oop_balance_scope') == 'family_fallback'):
        return None
    rows = terms.get('reported_options') or benefits.get('reported_options') or []

    def selected(key, kind, service, level, networks):
        matches = [row for row in rows if row.get('id') == terms.get(key)
                   and row.get('kind') == kind and row.get('service_type_code') == service
                   and row.get('coverage_level') == level and row.get('network') in networks
                   and row.get('plan_association') == 'medical' and not row.get('procedure_code')
                   and not row.get('diagnosis_scoped')]
        return matches[0] if len(matches) == 1 and terms.get(key) else {}

    copay = selected('copay_id', 'copay', '98', 'INDIVIDUAL', {'IN_NETWORK', 'IN_AND_OUT_OF_NETWORK'})
    coins = selected('coinsurance_id', 'coinsurance', '98', 'INDIVIDUAL', {'IN_NETWORK'})
    family = selected('family_deductible_id', 'deductible', '30', 'FAMILY', {'IN_NETWORK'})
    oop = selected('oop_id', 'out_of_pocket', '30', 'INDIVIDUAL', {'IN_NETWORK'})
    if (not all((copay, coins, family, oop)) or type(family.get('plan_index')) is not int
            or any(row.get('plan_index') != family['plan_index'] for row in (copay, coins, oop))
            or any(str(row.get('payer_note') or '').strip().upper() != 'BENEFITCLASS-SPECIALIST'
                   for row in (copay, coins))
            or copay.get('amount_cents') != 0
            or terms.get('deductible_id') != family['id'] or family['id'] not in (terms.get('deductible_applicability_ids') or [])
            or 'DEDUCTIBLE APPLIES TO ALL BENEFITS UNLESS OTHERWISE INDICATED' not in str(family.get('payer_note') or '').upper()
            or family.get('time_period') != 'REMAINING' or oop.get('time_period') != 'REMAINING'
            or type(family.get('amount_cents')) is not int or family['amount_cents'] <= 0
            or family['amount_cents'] != terms.get('deductible_remaining_cents')
            or type(oop.get('amount_cents')) is not int or oop['amount_cents'] < 0
            or oop['amount_cents'] != terms.get('oop_remaining_cents')):
        return None
    try:
        percent = Decimal(str(coins.get('percent')))
        agreed = Decimal(str(terms.get('coinsurance_percent')))
    except InvalidOperation:
        return None
    if not percent.is_finite() or not 0 <= percent <= 100 or percent != agreed:
        return None
    if any(row.get('kind') == 'deductible' and row.get('service_type_code') == '30'
           and row.get('coverage_level') == 'INDIVIDUAL' and row.get('network') == 'IN_NETWORK'
           and row.get('time_period') == 'REMAINING' and row.get('plan_index') == family['plan_index']
           for row in rows):
        return None
    family_limits = {row.get('amount_cents') for row in rows if row.get('kind') == 'out_of_pocket'
        and row.get('service_type_code') == '30' and row.get('coverage_level') == 'FAMILY'
        and row.get('network') == 'IN_NETWORK' and row.get('time_period') == 'REMAINING'
        and row.get('plan_index') == family['plan_index'] and row.get('plan_association') == 'medical'}
    if len(family_limits) > 1 or any(type(value) is not int or value < 0 for value in family_limits):
        return None
    deductible = min(fee, family['amount_cents'])
    coinsurance = int((Decimal(fee - deductible) * percent / 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    target = min(deductible + coinsurance, oop['amount_cents'], *family_limits)
    payments = (review or {}).get('payments') or {}
    paid = payments.get('amount_cents') if payments.get('reference') else (result.get('arrival_collection') or {}).get('payments_received_cents')
    if paid is not None and (type(paid) is not int or paid < 0):
        return None
    return {'amount_cents': max(0, target - (paid or 0)), 'reference_total_cents': target,
            'clinic_fee_reference_cents': fee, 'deductible_cents': deductible,
            'coinsurance_cents': coinsurance, 'coinsurance_percent': str(percent)}


def apply_scoped_fee(result: dict, guidance: dict, review: dict | None) -> bool:
    decision = quote_scoped_fee(result, review)
    if decision is None:
        return False
    policy = result['collection_policy']
    fee, deductible, coinsurance = (decision[key] for key in ('clinic_fee_reference_cents', 'deductible_cents', 'coinsurance_cents'))
    guidance.update(amount_cents=decision['amount_cents'], status='estimated',
        basis='bcbstx_refundable_advance', reference_total_cents=decision['reference_total_cents'],
        bluecard_family_deposit=decision,
        clinic_fee_reference_cents=fee,
        reason=(f'Collect a refundable BlueCard office deposit using the ${fee / 100:.2f} scoped BCBSTX fee. '
                f'Apply ${deductible / 100:.2f} to the reported family deductible, then '
                f'{decision["coinsurance_percent"]}% coinsurance on the remaining fee (${coinsurance / 100:.2f}), '
                'capped by the individual out-of-pocket balance and reduced by verified payments. '
                'Apply the advance to the claim and refund any excess.'),
        patient_message='This refundable deposit will be applied to the processed claim.',
        collection_rule={'mode': 'bluecard_family_office_refundable_deposit',
                         'reference': policy['reference'], 'approved_at': policy['approved_at']})
    guidance.pop('policy_setup_required', None)
    guidance.pop('positive_advance_policy_missing', None)
    return True


def apply(result: dict, guidance: dict, review: dict | None, *, safe: bool,
          qmb_protected: bool, qmb_unresolved: bool) -> None:
    if guidance.get('amount_cents') is None and safe and not qmb_protected and not qmb_unresolved:
        if apply_scoped_fee(result, guidance, review):
            return
    policy = result.get('collection_policy') or {}
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    identity = result.get('identity') or {}
    auth = result.get('cpt_authorization') or {}
    verifier = (((result.get('plan_details') or {}).get('stedi') or {})
                .get('verification_payer') or {})
    reference = result.get('temporary_rate_reference') or {}
    codes = result.get('codes') or []
    if (guidance.get('amount_cents') is not None or not safe or qmb_protected or qmb_unresolved
            or policy.get('mode') != 'collect_supported_advance'
            or policy.get('allow_bluecard_office_refundable_deposit') is not True
            or not all(policy.get(key) for key in ('approved_by', 'approved_at', 'reference'))
            or result.get('reference_benefits') or result.get('payment_mode') == 'cash'
            or not any(name in str(result.get('payer') or '').casefold()
                       for name in ('blue cross', 'bcbstx', 'blue shield'))
            or (result.get('stedi_payer') or {}).get('id') != 'QDTRP'
            or not verifier.get('payer_id') or verifier['payer_id'] == 'QDTRP'
            or not verifier.get('evidence_path')
            or benefits.get('active') is not True or benefits.get('service_date_matches') is not True
            or not verified_in_network(benefits) or benefits.get('has_secondary')
            or benefits.get('network_conflict') or benefits.get('historical_only')
            or benefits.get('coverage_status_conflict') or benefits.get('coverage_dates_invalid')
            or (result.get('card_check') or {}).get('status') in {'conflict', 'mismatch'}
            or price.get('mode') != 'services' or price.get('service_issues')
            or len(lines) != 1 or len(codes) != 1 or len(result.get('selected_ids') or []) != 1
            or auth.get('state') != 'complete' or auth.get('pos') != '11'
            or auth.get('network') != 'in_network' or not identity.get('binding')
            or auth.get('patient_binding') != identity['binding']
            or reference.get('complete') is not True
            or not any(name in str(reference.get('source') or '').casefold()
                       for name in ('blue cross', 'bcbstx'))
            or len(reference.get('lines') or []) != 1):
        return
    line, code, fee_row = lines[0], codes[0], reference['lines'][0]
    terms = line.get('benefits') or {}
    if (line.get('code') != '99203' or line.get('units') != 1 or line.get('modifiers')
            or line.get('allowed_cents') is not None
            or result['selected_ids'][0] != line.get('id')
            or code.get('id') != line.get('id') or code.get('code') != '99203'
            or code.get('units') != 1 or code.get('modifiers')
            or terms.get('active') is not True or terms.get('network_status') != 'in_network'
            or terms.get('service_date_matches') is False or terms.get('source_errors')
            or terms.get('has_secondary') or terms.get('coverage_status_conflict')
            or terms.get('coverage_dates_invalid')
            or terms.get('copay_cents') not in (None, 0)
            or terms.get('coinsurance_percent') not in (None, '20', '20.0', '20.00')
            or fee_row.get('id') != line.get('id') or fee_row.get('code') != '99203'
            or fee_row.get('units') != 1 or fee_row.get('modifiers')
            or not str(fee_row.get('source_reference') or '').startswith('library:')
            or type(fee_row.get('unit_reference_cents')) is not int
            or not 0 < fee_row['unit_reference_cents'] <= 100_000_000):
        return
    options = benefits.get('reported_options') or []
    medical = lambda row: row.get('network') == 'IN_NETWORK' and row.get('plan_association') == 'medical'
    family = [row for row in options if medical(row) and row.get('kind') == 'deductible'
              and row.get('service_type_code') == '30' and row.get('coverage_level') == 'FAMILY'
              and row.get('time_period') == 'REMAINING'
              and type(row.get('amount_cents')) is int and row['amount_cents'] >= 0]
    specialist = [row for row in options if medical(row) and row.get('kind') == 'coinsurance'
                  and row.get('service_type_code') == '98'
                  and row.get('coverage_level') == 'INDIVIDUAL'
                  and str(row.get('payer_note') or '').strip().upper() == 'BENEFITCLASS-SPECIALIST'
                  and str(row.get('percent')) in {'20', '20.0', '20.00'}]
    if len(family) != 1 or len(specialist) != 1:
        return
    plan_index = family[0].get('plan_index')
    if plan_index is None or specialist[0].get('plan_index') != plan_index:
        return
    scoped = [row for row in options if medical(row) and row.get('plan_index') == plan_index]
    copays = [row for row in scoped if row.get('kind') == 'copay'
              and row.get('service_type_code') == '98'
              and (not row.get('payer_note') or
                   str(row['payer_note']).strip().upper() == 'BENEFITCLASS-SPECIALIST')]
    oop = [row for row in scoped if row.get('kind') == 'out_of_pocket'
           and row.get('service_type_code') == '30'
           and row.get('coverage_level') == 'INDIVIDUAL'
           and row.get('time_period') == 'REMAINING']
    if (len(copays) != 1 or type(copays[0].get('amount_cents')) is not int
            or copays[0]['amount_cents'] != 0
            or len(oop) != 1 or type(oop[0].get('amount_cents')) is not int
            or oop[0]['amount_cents'] != benefits.get('oop_remaining_cents')
            or any(row.get('kind') == 'deductible'
                   and ((row.get('service_type_code') == '30'
                         and row.get('coverage_level') == 'INDIVIDUAL'
                         and row.get('time_period') == 'REMAINING')
                        or (row.get('service_type_code') == '98' and
                            str(row.get('payer_note') or '').upper().startswith('BENEFITCLASS-SPECIALIST')))
                   for row in scoped)):
        return
    fee = fee_row['unit_reference_cents']
    deductible = min(fee, family[0]['amount_cents'])
    # Twenty percent of whole cents, rounded to the nearest cent.
    coinsurance = (fee - deductible + 2) // 5
    target = min(deductible + coinsurance, oop[0]['amount_cents'])
    if target <= 0:
        return
    payments = (review or {}).get('payments') or {}
    paid = (payments.get('amount_cents') if payments.get('reference') else
            (result.get('arrival_collection') or {}).get('payments_received_cents'))
    if type(paid) is not int or paid < 0:
        paid = 0
    guidance.update(amount_cents=max(0, target - paid), status='estimated',
        basis='bcbstx_refundable_advance', reference_total_cents=target,
        clinic_fee_reference_cents=fee,
        reason=('Collect a refundable BlueCard office deposit using the scoped BCBSTX clinic fee '
                'and the reported family deductible, specialist coinsurance and out-of-pocket balance. '
                'The fee is not the member-specific allowed amount. Apply the deposit to the processed '
                'claim and refund any excess within 30 days.'),
        patient_message=('This is a refundable clinic deposit, not your final insurance share. '
                         'Any excess will be refunded after your claim is processed.'),
        collection_rule={'mode': 'bluecard_family_office_refundable_deposit',
                         'reference': policy['reference'], 'approved_at': policy['approved_at']})
    guidance.pop('policy_setup_required', None)
    guidance.pop('positive_advance_policy_missing', None)
