"""Refundable BlueCard office deposit from an independently matched eCW policy."""

from app.insurance.identity import patient_plan_applies
from app.insurance.network_participation import verified_in_network


PRODUCT = 'EXCELLUS BLUE PPO SIGNATURE DEDUCTIBLE 3'


def apply(result: dict, guidance: dict, review: dict | None, *, blocked: bool) -> None:
    """Ignore card OCR only when eCW, payer identity, visit benefits and policy agree."""
    benefits = result.get('benefits') or {}
    identity = result.get('identity') or {}
    policy = result.get('collection_policy') or {}
    plan = ((result.get('plan_details') or {}).get('stedi') or {})
    card = result.get('card_check') or {}
    price = result.get('price_range') or {}
    reference = result.get('temporary_rate_reference') or {}
    codes = result.get('codes') or []
    lines = price.get('lines') or []
    rates = reference.get('lines') or []
    if (blocked or guidance.get('amount_cents') is not None
            or result.get('nmct_bcbstx_refundable_advance_enabled') is not True
            or result.get('payment_mode') == 'cash' or result.get('reference_benefits')
            or result.get('ecw_active_coverage_count') != 1
            or card.get('status') in {'multiple_cards', 'mismatch'}
            or card.get('status') == 'conflict' and card.get('conflicts') != ['member_id']
            or (result.get('stedi_payer') or {}).get('id') != 'QDTRP'
            or plan.get('names') != [PRODUCT]
            or not (plan.get('verification_payer') or {}).get('evidence_path')
            or str(result.get('checked_at') or '')[:10] != result.get('service_date')
            or policy.get('mode') != 'collect_supported_advance'
            or policy.get('allow_bluecard_office_refundable_deposit') is not True
            or not all(policy.get(key) for key in ('approved_by', 'approved_at', 'reference'))
            or identity.get('status') != 'matched' or identity.get('match_version') != 2
            or not identity.get('binding') or identity.get('differences')
            or identity.get('policy_differences')
            or benefits.get('active') is not True
            or benefits.get('service_date_matches') is False
            or not patient_plan_applies(benefits, identity, str(result.get('service_date') or ''))
            or not verified_in_network(benefits)
            or (result.get('network_evidence') or {}).get('decision') != 'confirmed_participating'
            or benefits.get('has_secondary') or benefits.get('coverage_status_conflict')
            or benefits.get('coverage_dates_invalid') or benefits.get('network_conflict')
            or benefits.get('historical_only') or benefits.get('source_errors')
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or result.get('refresh_requires_selection') is True
            or price.get('mode') != 'services' or price.get('service_issues')
            or len(codes) != len(lines) or len(lines) != 1
            or len(rates) not in {0, 1}
            or rates and (reference.get('complete') is not True
                or not any(name in str(reference.get('source') or '').casefold()
                           for name in ('blue cross', 'bcbstx')))):
        return
    line, code, rate = lines[0], codes[0], rates[0] if rates else {}
    terms = line.get('benefits') or {}
    fallback_fee = (line.get('allowed_cents')
                    if line.get('allowed_basis') == 'bcbstx_rate_fallback'
                    and (line.get('rate_resolution') or {}).get('status') == 'RESOLVED'
                    and str(line.get('rate_source') or '').startswith('library:') else None)
    fee = rate.get('unit_reference_cents') if rates else fallback_fee
    deductible = benefits.get('deductible_remaining_cents')
    oop = benefits.get('oop_remaining_cents')
    if (line.get('code') != '99203' or line.get('units') != 1 or line.get('modifiers')
            or line.get('allowed_cents') is not None and fallback_fee != fee
            or result.get('selected_ids') != [line.get('id')]
            or code.get('id') != line.get('id') or code.get('code') != '99203'
            or code.get('units') != 1 or code.get('modifiers')
            or terms.get('active') is not True or terms.get('service_date_matches') is False
            or terms.get('network_status') != 'in_network' or terms.get('source_errors')
            or terms.get('has_secondary') or terms.get('coverage_status_conflict')
            or terms.get('coverage_dates_invalid')
            or terms.get('deductible_applies') is not True
            or terms.get('copay_cents') not in (None, 0)
            or str(terms.get('coinsurance_percent')) not in {'20', '20.0', '20.00'}
            or terms.get('deductible_remaining_cents') != deductible
            or terms.get('oop_remaining_cents') != oop
            or rates and (rate.get('id') != line.get('id') or rate.get('code') != '99203'
                or rate.get('units') != 1 or rate.get('modifiers')
                or not str(rate.get('source_reference') or '').startswith('library:'))
            or type(fee) is not int or not 0 < fee <= 100_000_000
            or type(deductible) is not int or deductible < 0
            or type(oop) is not int or oop <= 0):
        return
    medical = lambda row: row.get('network') == 'IN_NETWORK' and row.get('plan_association') == 'medical'
    options = benefits.get('reported_options') or []
    def remaining(kind: str) -> list[dict]:
        return [row for row in options if medical(row) and row.get('kind') == kind
                and row.get('service_type_code') == '30'
                and row.get('coverage_level') == 'INDIVIDUAL'
                and row.get('time_period') == 'REMAINING']
    deductibles, limits = remaining('deductible'), remaining('out_of_pocket')
    coins = [row for row in options if medical(row) and row.get('kind') == 'coinsurance'
             and row.get('service_type_code') == '98'
             and row.get('id') == terms.get('coinsurance_id')]
    if (len(deductibles) != 1 or deductibles[0].get('amount_cents') != deductible
            or len(limits) != 1 or limits[0].get('amount_cents') != oop
            or len(coins) != 1 or str(coins[0].get('percent')) not in {'20', '20.0', '20.00'}
            or 'OFFICE VISITS' not in str(coins[0].get('payer_note') or '').upper()
            or len({row.get('plan_index') for row in (*deductibles, *limits, *coins)}) != 1
            or deductibles[0].get('plan_index') is None
            or any(medical(row) and row.get('kind') == 'copay'
                   and row.get('service_type_code') == '98'
                   and type(row.get('amount_cents')) is int and row['amount_cents'] > 0
                   and (not row.get('payer_note') or 'OFFICE' in str(row['payer_note']).upper())
                   for row in options)):
        return
    applied_deductible = min(fee, deductible)
    coinsurance = (fee - applied_deductible + 2) // 5
    target = min(applied_deductible + coinsurance, oop)
    if target <= 0:
        return
    payments = (review or {}).get('payments') or {}
    paid = (payments.get('amount_cents') if payments.get('reference') else
            (result.get('arrival_collection') or {}).get('payments_received_cents'))
    if type(paid) is not int or paid < 0:
        paid = 0
    money = lambda value: f'${value // 100:,}.{value % 100:02d}'
    guidance.update(amount_cents=max(0, target - paid), status='estimated',
        basis='bcbstx_refundable_advance', reference_total_cents=target,
        clinic_fee_reference_cents=fee,
        reason=(f'Refundable BlueCard office deposit: min({money(fee)} clinic fee, '
                f'{money(deductible)} remaining individual deductible) = '
                f'{money(applied_deductible)}; 20% of the remaining fee = '
                f'{money(coinsurance)}; capped by {money(oop)} individual out-of-pocket '
                f'remaining; less {money(paid)} recorded payments. The card differs from '
                'the independently matched eCW policy and remains for staff review. '
                'The clinic fee is not the payer allowance. Apply the deposit to the '
                'processed claim and refund any excess within 30 days.'),
        patient_message=('This is a refundable clinic deposit for your office visit, '
                         'not your final insurance share. Any excess will be refunded '
                         'after your claim is processed.'),
        collection_rule={'mode': 'bluecard_individual_office_refundable_deposit',
                         'reference': policy['reference'], 'approved_at': policy['approved_at']})
    guidance.pop('policy_setup_required', None)
    guidance.pop('positive_advance_policy_missing', None)
