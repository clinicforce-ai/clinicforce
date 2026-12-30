"""Finalize collection guidance after payer and policy decisions."""

from app.insurance import encounter_summary, nmct_visit_policy
from app.insurance.collection import office_only, medicare_dbs_advance, bcbstx_specialist_floor, bluecard_family_deposit, visit_copay
from app.insurance.collection.contract_advance import note_bcbstx_fallback
from app.insurance.pricing.family_deductible import FAMILY_DEFAULT_SOURCE


def finalize(result: dict, guidance: dict, review: dict | None, lines: list[dict],
             safe: bool, amount: int | None, note: dict | None, assumptions: list,
             build_collection) -> dict:
    for line in lines:
        mapped = 'needs mapping' not in line.get('benefit_basis', '')
        terms = (line.get('benefits') or {}) if mapped else {}
        guidance['services'].append({'id': line.get('id'), 'code': line.get('code'),
            'benefit_source': line.get('benefit_source') or result.get('benefit_source'), 'benefit': (line.get('benefit_basis') or 'Applicable service benefits') if mapped else 'Benefit determined when claim is processed',
            'patient_cents': (medicare_dbs_advance.line_share(guidance, line) if guidance['basis'] == 'medicare_dbs_refundable_advance' else guidance.get('primary_medicare_share_cents') if guidance['basis'] == 'medicare_primary_coinsurance_advance' else (line.get('calculation') or {}).get('patient_cents') if safe and amount is not None and guidance['basis'] != 'claim_after_service' else None),
            'oop_remaining_cents': terms.get('oop_remaining_cents'),
            'oop_balance_scope': terms.get('oop_balance_scope'),
            'copay_cents': terms.get('copay_cents'), 'coinsurance_percent': terms.get('coinsurance_percent'),
            'deductible_remaining_cents': terms.get('deductible_remaining_cents'), 'deductible_annual_cents': terms.get('deductible_annual_cents'),
            'deductible_balance_scope': terms.get('deductible_balance_scope'),
            'deductible_applicability': terms.get('deductible_applicability', 'UNKNOWN'),
            'selected_benefit_ids': list(dict.fromkeys([*(terms.get('selected_benefit_ids') or []),
                *[terms[key] for key in ('deductible_id', 'oop_id') if terms.get(key)]]))})
        for key in ('copay_limit_ids', 'deductible_waiver_ids', 'deductible_applicability_ids', 'family_oop_ids'):
            guidance['services'][-1]['selected_benefit_ids'].extend(terms.get(key) or [])
        if guidance['basis'] == 'out_of_pocket_limit': guidance['services'][-1]['patient_cents'] = 0
    if guidance['basis'] == 'ecw_billing_note':
        guidance['patient_message'] = ('No payment is requested at arrival under the recorded eCW billing instruction. Final responsibility follows claim processing.'
            if note['kind'] == 'no_collection' else 'This advance uses the office copay recorded by the clinic. Additional services and final responsibility follow claim processing.')
        for service in guidance['services']:
            service['patient_cents'] = None
    if guidance['amount_cents'] is not None and guidance['basis'] in {'patient_obligations', 'anticipated_services', 'bcbstx_proxy_advance', 'cigna_fee_proxy_advance', 'bcbstx_refundable_advance'}:
        error = encounter_summary.build({**result, 'collection_guidance': guidance}, review)['integrity_error']
        if error:
            reasons = {
                'patient_total_mismatch': 'The saved patient total differs from its selected CPT calculations',
                'line_amount_mismatch': 'A saved CPT patient share differs from its copay, deductible and coinsurance calculation',
                'collection_amount_mismatch': 'The saved collection differs from the selected CPT patient share after recorded payment',
            }
            guidance.update(amount_cents=None, status='action_required', basis='calculation_conflict',
                            integrity_error=error,
                            reason=f'{reasons[error]}. Rerun the insured estimate before collecting.',
                            patient_message='The clinic needs to recalculate the insurance advance for this visit.')
            for service in guidance['services']:
                service['patient_cents'] = None
    note_bcbstx_fallback(guidance, assumptions, lines)
    if (guidance['basis'] == 'office_copay' and guidance['amount_cents'] is not None
            and len(lines) == len([line for line in lines if str(line.get('code') or '').isdigit()
                 and (99202 <= int(line['code']) <= 99205 or 99212 <= int(line['code']) <= 99215)])):
        guidance['office_visit_copay_advance'] = {'amount_cents': guidance['amount_cents'], 'source': 'selected_office_benefit'}
    nmct_visit_policy.label_selected_copay(result, guidance, lines)
    guidance = guidance if result.get('_office_only_eval') else office_only.apply(result, review, guidance, build_collection)
    if (type(guidance.get('amount_cents')) is int and guidance['amount_cents'] > 0
            and any((line.get('benefits') or {}).get(key) == 'family_fallback'
                    for line in lines for key in ('deductible_balance_scope', 'oop_balance_scope'))):
        if (guidance.get('collection_rule') or {}).get('mode') == 'bluecard_family_office_refundable_deposit':
            decision = bluecard_family_deposit.quote_scoped_fee(result, review)
            if decision and guidance.get('bluecard_family_deposit') == decision and guidance['amount_cents'] == decision['amount_cents']:
                return guidance
        policy = result.get('collection_policy') or {}
        if (safe and len(lines) == 1 and not note
                and guidance['basis'] in {'anticipated_services', 'patient_obligations'}
                and result.get('nmct_bcbstx_refundable_advance_enabled') is True
                and (result.get('stedi_payer') or {}).get('id') == 'QDTRP'
                and (result.get('price_range') or {}).get('complete') is True
                and lines[0].get('allowed_basis') in {'clinic_contract', 'bcbstx_rate_fallback'}
                and str(lines[0].get('rate_source') or '').startswith('library:')
                and policy.get('mode') == 'collect_supported_advance'
                and all(policy.get(key) for key in ('approved_by', 'approved_at', 'reference'))
                and (lines[0].get('benefits') or {}).get('deductible_default_source') == FAMILY_DEFAULT_SOURCE):
            guidance['reason'] += (' The payer states that the family deductible applies unless otherwise indicated; '
                                   'no specialist-office exception was returned. This is a refundable advance. '
                                   'Apply the payment to the claim and refund any excess.')
            return guidance
        reconciled_family_limit = all(
            (terms := line.get('benefits') or {}).get('deductible_balance_scope') != 'family_fallback'
            and (terms.get('oop_balance_scope') != 'family_fallback' or
                 terms.get('individual_oop_limit_not_applicable') is True
                 and type(terms.get('family_oop_remaining_cents')) is int
                 and terms['family_oop_remaining_cents'] > 0
                 and bool(terms.get('family_oop_id')))
            for line in lines)
        if reconciled_family_limit:
            guidance['reason'] += (' The payer reports no applicable individual out-of-pocket limit; '
                                   'the positive in-network family balance caps this refundable estimate.')
            return guidance
        if any((line.get('benefits') or {}).get('deductible_default_source') == 'bcbstx_epo_no_copay_rule'
               for line in lines):
            guidance['reason'] += ' The payer-reported family remaining balance was used as a provisional limit; reconcile the claim and refund any excess.'
            return guidance
        guidance.update(amount_cents=None, status='action_required', basis='missing_collection_inputs',
                        family_balance_confirmation_required=True,
                        reason='The family balance supports a planning calculation, but the member-specific remaining limit is unknown. Confirm individual limits with the payer before a positive check-in collection.',
                        patient_message='The insured check-in amount is pending confirmation of individual benefit limits.')
        guidance.pop('office_visit_copay_advance', None)
        guidance.pop('copay_type', None)
        for service in guidance.get('services') or []:
            service['patient_cents'] = None
    bcbstx_specialist_floor.apply(result, guidance, review)
    bcbstx_specialist_floor.apply_deductible_office(result, guidance, review, safe=safe)
    return guidance if result.get('_office_only_eval') else visit_copay.apply(result, guidance, review)
