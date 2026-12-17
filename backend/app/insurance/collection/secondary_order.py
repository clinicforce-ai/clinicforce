"""Collection gates when a visit has a named secondary payer."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from app.insurance.stedi_benefits.payer_order import verified_primary_order
from app.insurance.stedi_payers import original_medicare_route
from app.insurance.insurance_product import classify


def state(result: dict) -> tuple[bool, bool, bool, bool]:
    recovery = result.get('recovery') or {}
    benefits = result.get('benefits') or {}
    unresolved = recovery.get('reason_code') == 'multiple_active_policies'
    conflict = recovery.get('reason_code') == 'same_policy_evidence_conflict'
    verified = verified_primary_order(result) and not conflict
    secondary_name = str((benefits.get('primary_secondary_order') or {}).get('secondary_payer') or '')
    medicare = verified and secondary_name.strip().casefold().startswith('medicare')
    return unresolved, conflict, verified and not medicare, medicare


def allowed_advance(amount: int | None, medicare_secondary: bool) -> int | None:
    return None if medicare_secondary and amount is not None and amount > 0 else amount


def action(medicare_secondary: bool) -> str:
    if medicare_secondary:
        return ('eCW and the primary payer list Medicare as secondary. Verify Medicare eligibility, '
                'submit the primary claim, then the Medicare secondary claim; collect any patient '
                'balance only after the remittance.')
    return 'More than one plan may pay for this visit. The collection amount depends on how those plans coordinate benefits.'


def original_medicare_office_share(result: dict, *, safe: bool, qmb_protected: bool) -> int | None:
    """Return a sourced Part B office share only when no other policy may pay."""
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    payer_id = (result.get('stedi_payer') or {}).get('id')
    names = ((benefits.get('plan_details') or {}).get('names') or
             ((result.get('plan_details') or {}).get('stedi') or {}).get('names'))
    original = (benefits.get('original_medicare') is True or
                original_medicare_route({'stediId': payer_id})
                and classify(names, payer_id=payer_id) == 'original_medicare')
    policy = result.get('collection_policy') if isinstance(result.get('collection_policy'), dict) else {}
    line = lines[0] if len(lines) == 1 else {}
    terms = line.get('benefits') or {}
    allowed = line.get('allowed_cents')
    patient = (line.get('calculation') or {}).get('patient_cents')
    remaining = terms.get('deductible_remaining_cents')
    assigned_prebooking = result.get('prebooking_medicare_assignment') is True
    if not (safe and not qmb_protected and original and benefits.get('has_secondary') is not True
            and not classify(names or [], payer_id=payer_id).startswith('medicare_advantage_')
            and not (benefits.get('medicare_part_b_secondary') or {}).get('status') == 'reported'
            and (result.get('recovery') or {}).get('reason_code') != 'multiple_active_policies'
            and policy.get('mode') != 'defer_to_claim'
            and price.get('mode') == 'services' and len(lines) == 1
            and not price.get('conditional') and not price.get('service_issues')
            and not line.get('conditions') and line.get('code') in {'99202', '99203', '99204', '99205',
                                                                     '99212', '99213', '99214', '99215'}
            and line.get('units') == 1 and line.get('allowed_basis') == 'medicare_fee_schedule'
            and type(allowed) is int and 0 < allowed <= 100_000_000
            and (terms.get('active') is True or terms.get('active') is None)
            and terms.get('service_date_matches') is not False
            and not any(terms.get(key) for key in ('source_errors', 'coverage_status_conflict',
                                                  'coverage_dates_invalid', 'network_conflict', 'historical_only'))
            and type(remaining) is int
            and (remaining == 0 or (assigned_prebooking and remaining > 0
                                   and terms.get('deductible_applicability') == 'APPLIES'))
            and terms.get('copay_cents') in {None, 0}):
        return None
    try:
        percent = Decimal(str(terms.get('coinsurance_percent')))
    except (InvalidOperation, ValueError, TypeError):
        return None
    deductible = min(remaining, allowed)
    coinsurance = int((Decimal(allowed - deductible) / 5).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    expected = deductible + coinsurance
    if not percent.is_finite() or percent != 20:
        return None
    return patient if (price.get('complete') is True and type(patient) is int
                       and price.get('patient_min_cents') == price.get('patient_max_cents') == patient
                       and patient == expected) else None


def apply_original_medicare_deferral(result: dict, guidance: dict, source_errors: list,
                                     member_bound: bool, adverse: bool) -> None:
    """Defer collection for a verified unpriced Original Medicare visit."""
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    payer_id = (result.get('stedi_payer') or {}).get('id')
    names = ((benefits.get('plan_details') or {}).get('names') or
             ((result.get('plan_details') or {}).get('stedi') or {}).get('names'))
    office_codes = {'99202', '99203', '99204', '99205',
                    '99212', '99213', '99214', '99215'}
    injection_plan = (price.get('mode') == 'services' and price.get('complete') is not True
                      and len(lines) in {1, 2}
                      and sum(line.get('code') == '96372' for line in lines) == 1
                      and all(line.get('code') in office_codes | {'96372'}
                              and line.get('units') == 1 for line in lines))
    scheduled = {row.get('id'): row for row in result.get('codes') or []
                 if row.get('source') == 'eCW scheduled service'}
    dbs_plan = (price.get('mode') == 'services' and len(lines) in {1, 2}
                and (price.get('complete') is not True or benefits.get('has_secondary') is True)
                and sum(line.get('code') in {'95970', '95983'} for line in lines) == 1
                and all(line.get('code') in office_codes | {'95970', '95983'}
                        and (line.get('units') == 1 or line.get('units') is None
                             and scheduled.get(line.get('id'), {}).get('code') == line.get('code'))
                        for line in lines))
    ncs_plan = (price.get('mode') == 'services' and price.get('complete') is not True
                and len(lines) == 1 and lines[0].get('code') in {str(code) for code in range(95907, 95914)}
                and lines[0].get('units') == 1 and not lines[0].get('modifiers')
                and not lines[0].get('conditions') and not price.get('service_issues')
                and result.get('selected_ids') == [lines[0].get('id')]
                and (lines[0].get('allowed_cents') is None
                     or (lines[0].get('benefits') or {}).get('deductible_remaining_cents') is None))
    uncoded_emg = (price.get('mode') == 'alternatives' and price.get('complete') is not True
                   and (result.get('service_plan') or {}).get('kind') == 'emg_ncs'
                   and (result.get('provisional_scenario') or {}).get('kind') == 'ncs_study_count'
                   and not result.get('selected_ids') and not benefits.get('has_secondary')
                   and not price.get('service_issues') and len(lines) == 7
                   and {line.get('code') for line in lines} == {str(code) for code in range(95907, 95914)}
                   and all(line.get('units') == 1 and not line.get('modifiers')
                           and not line.get('conditions') for line in lines))
    ncs_missing = []
    if ncs_plan:
        if lines[0].get('allowed_cents') is None:
            ncs_missing.append('the clinic has no approved Medicare fee for this CPT')
        if (lines[0].get('benefits') or {}).get('deductible_remaining_cents') is None:
            ncs_missing.append('Medicare did not report the remaining Part B deductible applicable to it')
    if ((benefits.get('original_medicare') is True or
         original_medicare_route({'stediId': payer_id})
         and classify(names, payer_id=payer_id) == 'original_medicare')
            and not classify(names or [], payer_id=payer_id).startswith('medicare_advantage_')
            and benefits.get('active') is True and benefits.get('service_date_matches') is not False
            and member_bound and not source_errors and not adverse
            and not benefits.get('coverage_status_conflict') and not benefits.get('coverage_dates_invalid')
            and not benefits.get('historical_only') and not benefits.get('network_conflict')
            and result.get('refresh_requires_selection') is not True
            and not result.get('eligibility_failure')
            and price.get('mode') in {'services', 'alternatives'} and lines
            and guidance.get('amount_cents') is None
            and (price.get('mode') == 'alternatives' or injection_plan or ncs_plan or dbs_plan or benefits.get('has_secondary')
                 or (result.get('recovery') or {}).get('reason_code') == 'multiple_active_policies')
            and (injection_plan or ncs_plan or uncoded_emg or dbs_plan or all(line.get('code') in office_codes
                                       and line.get('units') == 1 for line in lines))):
        guidance.update(amount_cents=0, status='zero_advance', basis='claim_after_service',
            reason=('Clinic policy collects no advance for this Original Medicare DBS visit. Use the documented device work, programming time and separately billable E/M service to code the claim; reconcile Medicare and any secondary remittance before determining a patient balance.'
                    if dbs_plan else
                    'Clinic policy collects $0 at arrival for this Original Medicare EMG booking while the order, nerve-study count, possible needle examination and billable CPT remain unconfirmed. Confirm the clinical plan, submit the documented claim and use the remittance to determine any later patient balance.'
                    if uncoded_emg else
                    'Clinic policy collects no advance for this unpriced Original Medicare injection visit. Confirm the route, medication, any separately billable E/M service and complete claim price; submit the claim and use the remittance to determine any later patient balance.'
                    if injection_plan else
                    f'Clinic policy collects $0 at arrival for the selected Original Medicare CPT {lines[0]["code"]} because {" and ".join(ncs_missing)}. Confirm the study count, submit the claim, and use the remittance to determine any later patient balance.'
                    if ncs_plan else
                    'Clinic policy collects no advance for a verified Original Medicare office visit. Submit the claim and use the remittance to determine any later patient balance.'),
            patient_message='No payment is requested at arrival. Final responsibility follows the processed Medicare claim and member protections.')
        guidance.pop('policy_setup_required', None)
        guidance.pop('positive_advance_policy_missing', None)
        guidance['collection_rule'] = {'mode': 'original_medicare_uncoded_emg_deferral' if uncoded_emg
                                         else 'original_medicare_dbs_deferral' if dbs_plan
                                         else 'original_medicare_injection_deferral' if injection_plan
                                         else 'original_medicare_ncs_deferral' if ncs_plan
                                         else 'original_medicare_office_deferral',
            'reference': 'Clinic Original Medicare collection policy'}


def apply_part_b_deferral(result: dict, guidance: dict, source_errors: list,
                          member_bound: bool, ma_ppo: bool) -> None:
    """CMS MSP office collection decision; never resolves final claim order."""
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    if (benefits.get('active') is True and benefits.get('service_date_matches') is not False
            and member_bound and not ma_ppo
            and (benefits.get('medicare_part_b_secondary') or {}).get('status') == 'reported'
            and not source_errors and not benefits.get('coverage_status_conflict')
            and not benefits.get('coverage_dates_invalid') and not benefits.get('historical_only')
            and (result.get('recovery') or {}).get('reason_code') != 'same_policy_evidence_conflict'
            and not benefits.get('network_conflict')
            and result.get('refresh_requires_selection') is not True
            and price.get('mode') == 'services' and len(lines) == 1
            and lines[0].get('code') in {'99202', '99203', '99204', '99205',
                                        '99212', '99213', '99214', '99215'}
            and lines[0].get('units') == 1):
        guidance.update(amount_cents=0, status='zero_advance', basis='claim_after_service',
            reason=('The payer reports Original Medicare Part B as secondary for this patient. '
                    'Collect no office copay at check-in; submit the claims and use the remittances '
                    'to determine any later patient balance.'),
            patient_message=('No payment is requested at arrival. Final responsibility follows '
                             'the primary and Medicare secondary claims.'))
        guidance.pop('policy_setup_required', None)
        guidance.pop('positive_advance_policy_missing', None)
        guidance['collection_rule'] = {'mode': 'cms_msp_part_b_deferral',
            'reference': 'CMS Medicare Secondary Payer Manual, Chapter 5, section 40.7.6'}
