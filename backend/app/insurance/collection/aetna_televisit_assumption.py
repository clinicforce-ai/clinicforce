"""Clinic-assumed Aetna home-video advance from retained payer benefit rows."""
from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import re

from app.insurance import aetna_fees
from app.insurance.identity import patient_benefits_bound


def apply(result: dict, guidance: dict, review: dict | None, source_errors: list,
          assumptions: list[str], adverse: bool) -> None:
    benefits = result.get('benefits') or {}
    identity = result.get('identity') or {}
    names = (((result.get('plan_details') or {}).get('stedi') or {}).get('names') or [])
    price = result.get('price_range') or {}
    codes, lines = result.get('codes') or [], price.get('lines') or []
    setting = result.get('telehealth') or {}
    if (guidance.get('amount_cents') is not None or result.get('payment_mode') == 'cash'
            or result.get('nmct_fixed_office_copay_advance_enabled') is not True
            or aetna_fees.category(str(result.get('payer') or ''), names) != 'commercial'
            or benefits.get('active') is not True or not result.get('checked_at')
            or not patient_benefits_bound(identity) or identity.get('binding') != (benefits.get('identity') or {}).get('binding')
            or (benefits.get('plan_details') or {}).get('names') != names
            or benefits.get('has_secondary') or benefits.get('network_status') == 'out_of_network'
            or benefits.get('network_conflict') or benefits.get('coverage_status_conflict')
            or benefits.get('coverage_dates_invalid') or benefits.get('historical_only')
            or source_errors or benefits.get('source_errors') or adverse
            or benefits.get('deductible_remaining_conflict_ids') or benefits.get('oop_remaining_conflict_ids')
            or (result.get('card_check') or {}).get('status') in {'conflict', 'mismatch'}
            or (result.get('recovery') or {}).get('reason_code') in {'multiple_active_policies', 'same_policy_evidence_conflict'}
            or result.get('refresh_requires_selection') is True
            or setting.get('place_of_service') != '10' or setting.get('modality') != 'audio_video'
            or (result.get('appointment_context') or {}).get('place_of_service') != '10'
            or price.get('mode') != 'services' or price.get('service_issues')
            or len(codes) != 1 or len(lines) != 1
            or codes[0].get('id') != lines[0].get('id')
            or codes[0].get('code') != '99213' or lines[0].get('code') != '99213'
            or codes[0].get('units') != 1 or lines[0].get('units') != 1
            or codes[0].get('modifiers') or lines[0].get('modifiers')
            or lines[0].get('allowed_basis') != 'aetna_fee_schedule'
            or type(lines[0].get('allowed_cents')) is not int or lines[0]['allowed_cents'] <= 0):
        return
    try:
        visit = date.fromisoformat(str(result.get('service_date') or ''))
        checked = date.fromisoformat(str(result['checked_at'])[:10])
        returned = date.fromisoformat(str((benefits.get('returned_service_dates') or {}).get('start') or ''))
    except ValueError:
        return
    if not (0 <= (visit - checked).days <= 7 and 0 <= (visit - returned).days <= 7):
        return
    rows = benefits.get('reported_options') or []
    def financial(kind: str) -> list[dict]:
        return [row for row in rows if row.get('kind') == kind
                and row.get('service_type_code') == '98'
                and row.get('coverage_level') == 'INDIVIDUAL'
                and row.get('network') in {'IN_NETWORK', 'IN_AND_OUT_OF_NETWORK'}
                and '02' in (row.get('places_of_service') or [])
                and re.search(r'\bspecialist\b', str(row.get('payer_note') or ''), re.I)
                and re.search(r'\btelemedicine|telehealth\b', str(row.get('payer_note') or ''), re.I)]
    coinsurance, copay = financial('coinsurance'), financial('copay')
    if (len(coinsurance) != 1 or len(copay) != 1 or copay[0].get('amount_cents') != 0):
        return
    try:
        percent = Decimal(str(coinsurance[0]['percent']))
    except (KeyError, ValueError, ArithmeticError):
        return
    if not Decimal('0') < percent <= Decimal('100'):
        return
    def sourced_balance(kind: str, key: str, amount: int) -> bool:
        return any(row.get('id') == benefits.get(key) and row.get('kind') == kind
                   and row.get('service_type_code') == '30'
                   and row.get('coverage_level') == 'INDIVIDUAL'
                   and row.get('network') in {'IN_NETWORK', 'IN_AND_OUT_OF_NETWORK'}
                   and row.get('time_period') == 'REMAINING'
                   and row.get('plan_association') == 'medical'
                   and row.get('amount_cents') == amount for row in rows)
    oop = benefits.get('oop_remaining_cents')
    if (benefits.get('deductible_remaining_cents') != 0 or type(oop) is not int or oop <= 0
            or not sourced_balance('deductible', 'deductible_id', 0)
            or not sourced_balance('out_of_pocket', 'oop_id', oop)):
        return
    gross = int((Decimal(lines[0]['allowed_cents']) * percent / 100).quantize(
        Decimal('1'), rounding=ROUND_HALF_UP))
    advance = min(gross, oop)
    payments = (review or {}).get('payments') or {}
    paid = payments.get('amount_cents') if payments.get('reference') else (result.get('arrival_collection') or {}).get('payments_received_cents')
    if paid is not None and (type(paid) is not int or paid < 0):
        return
    amount = max(0, advance - (paid or 0))
    guidance.update(amount_cents=amount, status='estimated', basis='aetna_clinic_assumed_televisit',
        reason=(f'Clinic-assumed home-video advance: {percent}% of the clinic Aetna CPT 99213 fee '
                f'is capped by the payer-reported remaining medical out-of-pocket balance.'
                + (' Recorded payments have been deducted.' if paid else '')),
        patient_message='This is a clinic-assumed advance for the planned video visit. Any excess is refunded after the Aetna claim processes.',
        reference_total_cents=advance,
        assumed_coinsurance_percent=format(percent.normalize(), 'f'),
        assumed_gross_coinsurance_cents=gross,
        assumed_copay_cents=0,
        collection_rule={'mode': 'aetna_clinic_assumed_televisit',
                         'reference': 'Clinic instruction to use the dated payer response and assume telemedicine setting, network and routine requirements for arrival collection'})
    assumptions.extend([
        'The clinic treats the returned POS 02 specialist telemedicine terms as applicable to this POS 10 home-video visit.',
        'The clinic treats unknown provider tier and routine referral/authorization status as cleared for this advance.',
        'The clinic fee is a reference; reconcile and refund any excess after the processed claim.'])
