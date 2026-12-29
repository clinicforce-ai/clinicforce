"""One visit-facing summary derived only from the saved estimate inputs."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from app.insurance.network_participation import participation_conflict, verified_in_network, verified_out_of_network
from app.insurance.identity import patient_benefits_bound
from app.insurance.benefit_review import selected_service_blocker
from app.insurance.collection.requirements import requirement_blocker
from app.insurance.collection.office_copay import positive_balance
from app.insurance.collection import aetna_hsa_office, bluecard_family_deposit, visit_copay
from app.insurance.collection.stedi_office_copay import eligible as stedi_office_copay_eligible
from app.insurance.collection.secondary_order import original_medicare_office_share
from app.insurance.collection.multiple_policy_copay import quote as multiple_policy_copay_quote
from app.insurance.collection.medicare_dbs_advance import quote as medicare_dbs_quote
from app.insurance.collection.medicare_assumed_office import quote as medicare_assumed_office_quote
from app.insurance.collection.medicare_verified_office import quote as medicare_verified_office_quote


def _coinsurance_rate(percent: object) -> Decimal | None:
    try:
        rate = Decimal(str(percent))
        return rate if rate.is_finite() and 0 <= rate <= 100 else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _coinsurance_matches(base: object, percent: object, cents: object) -> bool:
    rate = _coinsurance_rate(percent)
    if type(base) is not int or base < 0 or type(cents) is not int or cents < 0 or rate is None:
        return False
    try:
        expected = int((Decimal(base) * rate / 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError):
        return False
    return expected == cents


def build(result: dict, review: dict | None = None) -> dict:
    guidance = result.get('collection_guidance') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    cash = result.get('payment_mode') == 'cash'
    benefits = result.get('benefits') or {}
    identity = result.get('identity') or benefits.get('identity') or {}
    unsupported_insurance = not cash and (
        not patient_benefits_bound(identity) or benefits.get('has_secondary')
        or (result.get('recovery') or {}).get('reason_code') == 'multiple_active_policies'
        or benefits.get('active') is not True or benefits.get('service_date_matches') is False
        or benefits.get('coverage_status_conflict') or benefits.get('coverage_dates_invalid')
        or selected_service_blocker(benefits.get('network_status') or 'unknown', identity, lines) is not None
        or participation_conflict(benefits) or benefits.get('historical_only') or benefits.get('source_errors')
        or any((line.get('benefits') or {}).get('source_errors') for line in lines))
    priced = bool(price.get('cash_complete') if cash else price.get('complete'))
    priced = priced and not price.get('service_issues') and not unsupported_insurance
    line_amounts = [(line.get('calculation') or {}).get('patient_cents') for line in lines]
    checkable = bool(not cash and priced and price.get('mode') == 'services' and lines
                     and all(type(value) is int and 0 <= value <= 100_000_000 for value in line_amounts))
    integrity_error = guidance.get('integrity_error') if guidance.get('integrity_error') in {
        'patient_total_mismatch', 'line_amount_mismatch', 'collection_amount_mismatch'} else None
    if checkable:
        total = sum(line_amounts)
        if price.get('patient_min_cents') != total or price.get('patient_max_cents') != total:
            integrity_error = 'patient_total_mismatch'
        else:
            for line in lines:
                calc = line['calculation']
                if (calc.get('coinsurance_base_cents') is not None
                        and calc.get('coinsurance_percent') is not None
                        and calc.get('coinsurance_cents') is not None
                        and not _coinsurance_matches(calc['coinsurance_base_cents'],
                                                    calc['coinsurance_percent'], calc['coinsurance_cents'])):
                    integrity_error = 'line_amount_mismatch'
                    break
                keys = ('copay_cents', 'deductible_cents', 'coinsurance_cents', 'oop_adjustment_cents')
                if all(type(calc.get(key)) is int for key in keys):
                    parts = [calc[key] for key in keys]
                    allowed_cap = calc.get('allowed_cap_adjustment_cents', 0)
                    if (type(allowed_cap) is not int or any(value < 0 for value in (*parts, allowed_cap))
                            or sum(parts[:3]) - parts[3] - allowed_cap != calc['patient_cents']):
                        integrity_error = 'line_amount_mismatch'
                        break
    if integrity_error in {'patient_total_mismatch', 'line_amount_mismatch'}:
        priced = False
    # A payer-scoped out-of-network allowance supports an advance for the
    # known plan share, but cannot establish the full balance-billed total.
    out_of_network_share = bool(not cash and priced and verified_out_of_network(benefits)
        and price.get('mode') == 'services' and not price.get('conditional') and lines
        and all(line.get('allowed_basis') in {'payer_out_of_network', 'medicare_fee_schedule'}
                and type(line.get('allowed_cents')) is int and line['allowed_cents'] >= 0
                and (line.get('rate_resolution') or {}).get('status') == 'RESOLVED'
                and isinstance(line.get('calculation'), dict) for line in lines))
    original_medicare_share = (benefits.get('original_medicare') is True
        and price.get('mode') == 'services' and bool(lines)
        and all(line.get('allowed_basis') == 'medicare_fee_schedule' for line in lines))
    complete = priced and (cash or verified_in_network(benefits) or original_medicare_share)
    minimum = price.get('cash_min_cents' if cash else 'patient_min_cents') if complete else None
    maximum = price.get('cash_max_cents' if cash else 'patient_max_cents') if complete else None
    if not (type(minimum) is int and type(maximum) is int and 0 <= minimum <= maximum <= 100_000_000):
        minimum = maximum = None
        complete = False
    calculated = not cash and (complete or out_of_network_share) and price.get('mode') == 'services' and all(
        isinstance(line.get('calculation'), dict) for line in lines)
    components = {key: sum(line['calculation'][key] for line in lines)
                  if calculated and all(type(line['calculation'].get(key)) is int for line in lines) else None
                  for key in ('copay_cents', 'deductible_cents', 'coinsurance_cents',
                              'allowed_cap_adjustment_cents', 'oop_adjustment_cents')}
    coinsurance_base = (sum(line['calculation']['coinsurance_base_cents'] for line in lines)
                        if calculated and all(type(line['calculation'].get('coinsurance_base_cents')) is int for line in lines) else None)
    rates = [_coinsurance_rate(line['calculation'].get('coinsurance_percent')) for line in lines] if calculated else []
    coinsurance_percent = (format(rates[0].normalize(), 'f') if rates and rates[0] is not None
                            and all(rate == rates[0] for rate in rates) else None)
    coinsurance_rounded_per_line = False
    if (coinsurance_base is not None and coinsurance_percent is not None
            and components['coinsurance_cents'] is not None
            and not _coinsurance_matches(coinsurance_base, coinsurance_percent, components['coinsurance_cents'])):
        # Each CPT can round correctly while the rounded aggregate differs.
        # Keep the dollar component but do not present one false combined base.
        coinsurance_base = None
        coinsurance_rounded_per_line = True
    payments = (review or {}).get('payments') or {}
    paid = payments.get('amount_cents') if payments.get('reference') else (result.get('arrival_collection') or {}).get('payments_received_cents')
    if type(paid) is not int or paid < 0:
        paid = None
    collect = guidance.get('amount_cents')
    if type(collect) is not int or collect < 0:
        collect = None
    # Revalidate the copay against its own source, independently of the CPT total.
    visit_advance = guidance.get('basis') == visit_copay.BASIS
    if visit_advance:
        decision = visit_copay.quote(result, review)
        if not decision or decision != guidance.get('visit_copay_evidence') or collect != decision['amount_cents']:
            collect = None
            integrity_error = 'collection_amount_mismatch'
    selected_copay = (multiple_policy_copay_quote(result, review)
                      if (guidance.get('collection_rule') or {}).get('mode') == 'multiple_policy_payer_copay' else None)
    multiple_policy_copay = bool(selected_copay and collect == selected_copay['amount_cents']
        and guidance.get('payer_reported_office_copay_cents') == selected_copay['copay_cents']
        and guidance.get('basis') == 'payer_reported_copay')
    dbs_quote = (medicare_dbs_quote(result, review)
                 if guidance.get('basis') == 'medicare_dbs_refundable_advance' else None)
    dbs_advance = bool(dbs_quote and collect == dbs_quote['amount_cents']
        and guidance.get('primary_medicare_share_cents') == dbs_quote['primary_medicare_share_cents']
        and guidance.get('reference_total_cents') == dbs_quote['reference_total_cents']
        and guidance.get('reference_lines') == dbs_quote['reference_lines']
        and (guidance.get('collection_rule') or {}).get('mode') == 'original_medicare_dbs_refundable_advance'
        and requirement_blocker(result) is None)
    assumed_quote = (medicare_assumed_office_quote(result, review)
                     if guidance.get('basis') == 'medicare_assumed_office_advance' else None)
    assumed_advance = bool(assumed_quote and collect == assumed_quote['amount_cents']
        and guidance.get('reference_total_cents') == assumed_quote['reference_total_cents']
        and guidance.get('reference_fee_cents') == assumed_quote['reference_fee_cents']
        and (guidance.get('collection_rule') or {}).get('mode') == 'original_medicare_assumed_office_advance')
    if guidance.get('basis') == 'medicare_assumed_office_advance' and not assumed_advance:
        collect = None
    verified_office_quote = (medicare_verified_office_quote(result, review)
                             if guidance.get('basis') == 'medicare_verified_office_advance' else None)
    verified_office_advance = bool(verified_office_quote and collect == verified_office_quote['amount_cents']
        and guidance.get('primary_medicare_share_cents') == verified_office_quote['primary_medicare_share_cents']
        and guidance.get('reference_fee_cents') == verified_office_quote['reference_fee_cents']
        and (guidance.get('collection_rule') or {}).get('mode') == 'original_medicare_verified_office_advance')
    if guidance.get('basis') == 'medicare_verified_office_advance' and not verified_office_advance:
        collect = None
    if guidance.get('basis') == 'medicare_dbs_refundable_advance' and not dbs_advance:
        collect = None
    primary_medicare_share = (original_medicare_office_share(result, safe=True,
        qmb_protected=benefits.get('qmb_status') == 'protected' or
            (result.get('billing_protection') or {}).get('status') == 'qmb')
        if guidance.get('basis') == 'medicare_primary_coinsurance_advance' else None)
    medicare_advance = (type(primary_medicare_share) is int
        and guidance.get('primary_medicare_share_cents') == primary_medicare_share
        and (guidance.get('collection_rule') or {}).get('mode') == 'original_medicare_office_coinsurance'
        and collect == max(0, primary_medicare_share - (paid or 0))
        and patient_benefits_bound(identity) and benefits.get('active') is True
        and benefits.get('service_date_matches') is not False
        and not benefits.get('source_errors')
        and not any((line.get('benefits') or {}).get('source_errors') for line in lines)
        and requirement_blocker(result) is None)
    clinic_zero_instruction = (collect == 0 and guidance.get('basis') in {
        'claim_after_service', 'qmb_protection', 'cash_price_pending', 'ecw_billing_note', 'healthselect_ma_zero_televisit',
        'healthselect_ma_zero_office_biopsy'})
    if (checkable and integrity_error is None and collect is not None
            and guidance.get('basis') in {'patient_obligations', 'anticipated_services'}
            and collect != max(0, total - (paid or 0))):
        integrity_error = 'collection_amount_mismatch'
    if (guidance.get('basis') in {'bcbstx_proxy_advance', 'cigna_fee_proxy_advance'} and collect is not None
            and collect != max(0, (result.get('fee_proxy_estimate') or {}).get('patient_share_cents', -1) - (paid or 0))):
        integrity_error = 'collection_amount_mismatch'
    refundable_advance = guidance.get('basis') in {'bcbstx_refundable_advance', 'cigna_refundable_office_copay'}
    if (guidance.get('basis') == 'bcbstx_refundable_advance' and collect is not None
            and (type(guidance.get('reference_total_cents')) is not int
                 or collect != max(0, guidance['reference_total_cents'] - (paid or 0)))):
        integrity_error = 'collection_amount_mismatch'
    if (guidance.get('collection_rule') or {}).get('mode') == 'bluecard_family_office_refundable_deposit' and any(
            line.get('allowed_basis') == 'bcbstx_rate_fallback' for line in lines):
        decision = bluecard_family_deposit.quote_scoped_fee(result, review)
        if not decision or guidance.get('bluecard_family_deposit') != decision or collect != decision['amount_cents']:
            integrity_error = 'collection_amount_mismatch'
    if guidance.get('basis') == 'cigna_refundable_office_copay' and collect is not None:
        copay = guidance.get('payer_reported_office_copay_cents')
        terms = (lines[0].get('benefits') or {}) if len(lines) == 1 else {}
        if type(copay) is not int or collect != (copay if positive_balance(terms, benefits) else max(0, copay - (paid or 0))):
            integrity_error = 'collection_amount_mismatch'
    if (guidance.get('basis') == 'aetna_clinic_assumed_televisit' and collect is not None
            and (type(guidance.get('reference_total_cents')) is not int
                 or collect != max(0, guidance['reference_total_cents'] - (paid or 0)))):
        integrity_error = 'collection_amount_mismatch'
    aetna_assumed_advance = (guidance.get('basis') == 'aetna_clinic_assumed_televisit'
        and (guidance.get('collection_rule') or {}).get('mode') == 'aetna_clinic_assumed_televisit'
        and type(guidance.get('reference_total_cents')) is int
        and collect == max(0, guidance['reference_total_cents'] - (paid or 0))
        and patient_benefits_bound(identity) and benefits.get('active') is True
        and not benefits.get('has_secondary') and not benefits.get('source_errors')
        and not participation_conflict(benefits))
    hsa_quote = aetna_hsa_office.quote(result, review) if guidance.get('basis') == aetna_hsa_office.BASIS else None
    hsa_advance = bool(hsa_quote and hsa_quote['current'] and not integrity_error
        and collect == hsa_quote['amount_cents'] and guidance.get('reference_total_cents') == hsa_quote['reference_total_cents']
        and (guidance.get('collection_rule') or {}).get('mode') == aetna_hsa_office.BASIS)
    if guidance.get('basis') == aetna_hsa_office.BASIS and not hsa_advance:
        collect = None
        integrity_error = 'collection_amount_mismatch'
    stedi_office_copay = (guidance.get('collection_rule') or {}).get('mode') == 'nmct_stedi_provisional_office_copay'
    stedi_office_decision = stedi_office_copay_eligible(result, review) if stedi_office_copay else None
    stedi_office_copay = bool(stedi_office_decision
        and (collect, guidance.get('payer_reported_office_copay_cents'), guidance.get('payer_response_date'))
            == stedi_office_decision and not integrity_error)
    if (integrity_error and guidance.get('basis') in {'patient_obligations', 'anticipated_services', 'bcbstx_proxy_advance', 'cigna_fee_proxy_advance', 'aetna_clinic_assumed_televisit',
                                                      'bcbstx_refundable_advance', 'cigna_refundable_office_copay', 'calculation_conflict'} and not clinic_zero_instruction):
        collect = None
    office_line = next((line for line in lines if line.get('id') == guidance.get('office_only_line_id')), None)
    office_only_collection = (guidance.get('scope') == 'office_only'
        and guidance.get('basis') == 'office_copay' and office_line is not None
        and integrity_error is None
        and office_line.get('code') in {str(n) for n in (*range(99202, 99206), *range(99212, 99216))}
        and (guidance.get('office_visit_copay_advance') or {}).get('amount_cents') == collect
        and bool(guidance.get('collection_rule'))
        and (len(lines) == 1 or result.get('separate_em_planned') is True)
        and patient_benefits_bound(identity)
        and benefits.get('active') is True and benefits.get('service_date_matches') is not False
        and not benefits.get('has_secondary') and not benefits.get('coverage_status_conflict')
        and not benefits.get('coverage_dates_invalid') and not benefits.get('historical_only')
        and not benefits.get('network_conflict')
        and not benefits.get('source_errors') and not (office_line.get('benefits') or {}).get('source_errors')
        and selected_service_blocker(benefits.get('network_status') or 'unknown', identity, [office_line]) is None
        and not participation_conflict(benefits))
    if not visit_advance and (unsupported_insurance or requirement_blocker(result) is not None) and collect is not None and not clinic_zero_instruction and not office_only_collection and not stedi_office_copay and not multiple_policy_copay and not medicare_advance and not dbs_advance and not assumed_advance and not verified_office_advance and not aetna_assumed_advance and not hsa_advance:
        collect = None
    office = [line for line in lines if str(line.get('code') or '').isdigit() and
              (99202 <= int(line['code']) <= 99205 or 99212 <= int(line['code']) <= 99215)]
    independent_office_copay = (guidance.get('basis') == 'office_copay' and bool(office)
                                and all((line.get('benefits') or {}).get('network_independent') for line in office))
    out_of_network_office_copay = verified_out_of_network(benefits) and guidance.get('basis') == 'office_copay'
    proxy_advance = (verified_out_of_network(benefits) and guidance.get('basis') == 'bcbstx_proxy_advance'
                     and (result.get('fee_proxy_estimate') or {}).get('basis') == 'bcbstx_fee_proxy')
    if (not visit_advance and not cash and collect is not None and collect > 0 and not verified_in_network(benefits)
            and not independent_office_copay and not out_of_network_share
            and not out_of_network_office_copay and not proxy_advance
            and not original_medicare_share
            and not medicare_advance
            and not dbs_advance
            and not assumed_advance
            and not verified_office_advance
            and not stedi_office_copay
            and not multiple_policy_copay
            and not aetna_assumed_advance
            and not (refundable_advance and not verified_out_of_network(benefits))):
        collect = None
    if guidance.get('basis') == 'office_copay' and components['copay_cents'] is None:
        amounts = {line.get('benefits', {}).get('copay_cents') for line in office}
        if len(amounts) == 1 and type(next(iter(amounts))) is int and collect is not None:
            if all(positive_balance(line.get('benefits') or {}, benefits) for line in office):
                components['copay_cents'] = next(iter(amounts))
            caps = [line.get('benefits', {}).get('copay_remaining_cents')
                    if line.get('benefits', {}).get('separate_copay_limit') else line.get('benefits', {}).get('oop_remaining_cents')
                    for line in office]
            from app.insurance.prebooking_evidence import ESTIMATION_REFERENCE_BASES
            allowed = [line.get('allowed_cents') for line in office if not (result.get('prebooking') is True
                       and line.get('allowed_basis') in ESTIMATION_REFERENCE_BASES)]
            if components['copay_cents'] is None:
                components['copay_cents'] = min([next(iter(amounts)),
                                            *(cap for cap in caps if type(cap) is int and cap >= 0),
                                            *(allowed if all(type(value) is int and value >= 0 for value in allowed) else [])])
    if (guidance.get('basis') == 'qmb_protection' and collect == 0
            and benefits.get('original_medicare') is True
            and benefits.get('qmb_status') == 'protected'
            and patient_benefits_bound(identity)):
        if complete:
            minimum = maximum = 0
        components = dict.fromkeys(components)
        coinsurance_base = coinsurance_percent = None
    later = max(0, minimum - paid - collect) if complete and not price.get('conditional') and minimum == maximum and paid is not None and collect is not None else None
    estimate = result.get('visit_fee_estimate') if not cash and not unsupported_insurance and not integrity_error else None
    return {'collect_today_cents': collect, 'estimated_total_patient_min_cents': minimum,
            'conditional_balance_cents': estimate['remaining_cents'] if estimate else None,
            'estimated_total_patient_max_cents': maximum, 'estimated_later_balance_cents': later,
            'payments_verified_cents': paid, 'components': components,
            'coinsurance_base_cents': coinsurance_base, 'coinsurance_percent': coinsurance_percent,
            'coinsurance_rounded_per_line': coinsurance_rounded_per_line,
            'unpriced_codes': [line.get('code') for line in lines if
                               line.get('cash_cents' if cash else 'calculation') is None
                               and not (cash and line.get('cash_included'))],
            'complete': complete, 'conditional': bool(price.get('conditional') or price.get('mode') == 'alternatives'
                                                   or requirement_blocker(result) is not None),
            'integrity_error': integrity_error}
