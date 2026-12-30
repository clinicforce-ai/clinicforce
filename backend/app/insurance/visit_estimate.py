"""Explainable visit-line calculations over protected payer and clinic evidence."""
from __future__ import annotations

from copy import deepcopy
from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from datetime import date, datetime

from app.insurance import commercial, cpt_rules, identity
from app.insurance.network_participation import verified_in_network
from app.insurance.collection.office_copay import visit_copay_amount
from app.insurance.pricing.visit import _workflow_condition, service_type, review_valid, resolve_requirements, price_lines


def clinical_group(code: str) -> str:
    return cpt_rules.service_definition(code)['group']


def is_telehealth(inputs: dict) -> bool:
    return any(re.search(r'\b(?:televisit|telehealth|telemedicine|video visit|virtual visit)\b',
                          str(inputs.get(field) or ''), re.I)
               for field in ('appointment_type', 'reason'))


def telehealth_pos_unresolved(inputs: dict) -> bool:
    """A clinic-location office POS does not describe a remote patient's location."""
    return is_telehealth(inputs) and (str(inputs.get('place_of_service') or '') not in {'10', '02'}
                                     or not inputs.get('telehealth_modality'))


def is_emg_visit(inputs: dict) -> bool:
    if type(inputs.get('emg_required')) is bool:
        return inputs['emg_required']
    if any(row.get('service_status') == 'scheduled' and row.get('code') in cpt_rules.NCS_CODES | cpt_rules.EMG_CODES
           for row in inputs.get('lines', [])):
        return True
    appointment_type = str(inputs.get('appointment_type') or '')
    if (re.search(r'\b(?:emg|ncs|electromyograph\w*|nerve conduction)\b', appointment_type, re.I)
            and not re.search(r'\b(?:possible|consider\w*|discuss\w*|if needed|no|not)\b', appointment_type, re.I)):
        return True
    reason = str(inputs.get('reason') or '')
    procedure = r'\b(?:emg|ncs|electromyograph\w*|nerve conduction)\b'
    # A possible future test is not today's booked procedure. Explicit orders win above.
    optional = r'\b(?:possible|potential|consider\w*|discuss\w*|may need|may require|if needed|if indicated|no|not)\b'
    for clause in re.split(r'[.;\n]', reason):
        for match in re.finditer(procedure, clause, re.I):
            before, after = clause[:match.start()], clause[match.end():]
            # Past testing and records to review do not schedule another study.
            prior_test = (re.search(r'\b(?:had|prior|previous|past|completed|performed|history(?:\s+of)?|review(?:\s+of)?)\b'
                                    r'(?:\s+(?:a|an|the|right|left|bilateral|hand|hands|arm|arms|leg|legs|nerve|conduction|needle|outside)){0,4}\s*$', before, re.I)
                          or re.search(r'^\s*(?:results?|reports?|records?|completed|done|performed)\b', after, re.I))
            if (not prior_test and not re.search(optional, before, re.I)
                    and not re.search(r'\b(?:if needed|if indicated|only if|as needed|may be needed)\b', after, re.I)):
                return True
    return False


def is_spinal_tap(inputs: dict, *, clinic_abbreviation: bool = False) -> bool:
    reason = str(inputs.get('reason') or '')
    for clause in re.split(r'[.;\n]', reason):
        if re.search(r'\b(?:spinal tap|lumbar puncture)\b', clause, re.I) and not re.search(
                r'\b(?:no|not|possible|consider\w*|discuss\w*|history|results?|review|if needed)\b', clause, re.I):
            return True
    # SP is a clinic-confirmed booking abbreviation, not a universal diagnosis.
    return clinic_abbreviation and str(inputs.get('appointment_reason') or '').strip().upper() == 'SP'


def service_plan(available: list[dict], inputs: dict, source: dict) -> dict:
    """Describe planning choices; past care is a suggestion, never a new order."""
    emg = is_emg_visit(inputs)
    order = ['nerve', 'muscle', 'visit', 'other'] if emg else ['visit', 'nerve', 'muscle', 'other']
    labels = {'visit': 'Office consultation', 'nerve': 'Nerve conduction study', 'muscle': 'Needle EMG', 'other': 'Other planned services'}
    descriptions = {'visit': 'Choose one anticipated visit level. Final coding follows the documented care.',
                    'nerve': 'Choose the range for the total planned nerve studies. These levels are alternatives.',
                    'muscle': 'Add muscle testing to the nerve study. Specify the limbs being examined.',
                    'other': 'Include only services expected at this appointment.'}
    groups = [{'id': key, 'label': labels[key], 'description': descriptions[key],
               'selection_mode': 'single' if key in {'visit', 'nerve'} else 'multiple',
               'role': 'Main service' if key == ('nerve' if emg else 'visit') else 'Additional services',
               'ids': [row['id'] for row in available if clinical_group(row['code']) == key]}
              for key in order if any(clinical_group(row['code']) == key for row in available)]
    scheduled = [row['id'] for row in available if row['source'] == 'eCW scheduled service']
    recommended = list(scheduled)
    basis = 'Planned services on this eCW appointment' if scheduled else ''
    for group in groups:
        if group['selection_mode'] == 'single' and len(set(scheduled) & set(group['ids'])) > 1:
            recommended = [key for key in recommended if key not in group['ids']]
            basis = 'eCW contains multiple records for alternative services. Choose the intended procedure for this visit.'
    if not scheduled:
        # Only use this patient's comparable completed visits. An empty or tied
        # history cannot establish a "most common" code or a clinical quantity.
        history = [row for row in source.get('recent_completed_appointments', [])
                   if (emg and any(code in cpt_rules.NCS_CODES for code in row.get('coded_services', [])))
                   or (not emg and inputs.get('visit_type') and row.get('visit_type') == inputs['visit_type'])]
        for group in groups:
            if group['id'] not in ({'nerve', 'muscle'} if emg else {'visit'}):
                continue
            counts = Counter(code for visit in history for code in set(visit.get('coded_services', [])))
            rows = [row for row in available if row['id'] in group['ids'] and counts[row['code']] > 0]
            if rows:
                highest = max(counts[row['code']] for row in rows)
                winners = [row for row in rows if counts[row['code']] == highest]
                if len(winners) == 1:
                    recommended.append(winners[0]['id'])
        if recommended:
            basis = f'Most frequent matching services in {len(history)} recent eCW visit(s) for this patient. Review for today’s plan.'
    return {'kind': 'emg_ncs' if emg else 'office' if inputs.get('visit_type') else 'other',
            'groups': groups, 'recommended_ids': recommended, 'recommendation_basis': basis,
            'history_count': len(source.get('recent_completed_appointments', []))}




def reconcile_eligibility(saved: dict, benefits: dict, checked_at: str | None) -> dict:
    """Reconcile dated coverage evidence; an in-force flag supplies no benefit amounts."""
    active = benefits.get('active')
    if benefits.get('benefit_source') == 'eCW saved eligibility':
        return {'requires_review': False, 'message': 'Current matched eCW eligibility supplies these service benefits; no Stedi check was needed.'}
    if saved.get('status') not in {'verified_active', 'verified_inactive'}:
        return {'requires_review': False, 'message': (
            'Current benefit information comes from Stedi; no usable current eCW eligibility was returned.' if type(active) is bool else
            'No usable current eCW or Stedi eligibility was returned. Payer verification is still needed.')}
    if type(active) is not bool:
        return {'requires_review': False, 'message': 'Current eCW eligibility is on file. Additional payer benefits are still needed for this visit.'}
    if active == saved.get('active'):
        return {'requires_review': False, 'message': 'eCW and Stedi agree on coverage. Stedi supplies the additional service benefits.'}
    try:
        newer = datetime.fromisoformat(checked_at.replace('Z', '+00:00')) > datetime.fromisoformat(saved['checked_at'].replace('Z', '+00:00'))
    except (AttributeError, KeyError, TypeError, ValueError):
        newer = False
    return {'requires_review': not newer, 'message': (
        'The newer Stedi check updates the earlier eCW coverage status. Both results are retained.' if newer else
        'Eligibility evidence conflicts: the eCW result is newer or the order of the checks is unknown. Refresh payer benefits before collection.')}


def arrival_collection(price: dict, benefits: dict, review: dict) -> dict:
    """At-service patient obligations, separate from the insurer's later payment."""
    result = {'amount_cents': None, 'estimated_cents': None, 'verified_copay_cents': None, 'status': 'verify', 'basis': 'patient_obligations',
              'prior_balance_cents': None, 'noncovered_cents': None, 'payments_received_cents': None,
              'reason': 'Verify coverage, planned services, benefits and approval requirements before collecting.'}
    if price.get('service_issues'):
        return result
    if benefits.get('active') is not True or not verified_in_network(benefits) or benefits.get('has_secondary') or benefits.get('service_date_matches') is False or not identity.patient_benefits_bound(benefits.get('identity')) or any('identity' in reason.lower() or 'evidence' in reason.lower() for reason in benefits.get('review_reasons', [])):
        return result
    same_alternative_total = (price.get('mode') == 'alternatives' and price.get('complete')
                              and price.get('patient_min_cents') is not None
                              and price.get('patient_min_cents') == price.get('patient_max_cents'))
    visit_copay = visit_copay_amount(price, benefits)
    if visit_copay is None and price.get('mode') == 'alternatives' and not price.get('conditional') and not same_alternative_total:
        # One office visit: collect a common verified copay only when every
        # possible level resolves to the same applicable benefit and approvals.
        lines = price.get('lines') or []
        office_codes = {str(n) for n in (*range(99202, 99206), *range(99212, 99216))}
        if lines and all(row.get('code') in office_codes and
                         all(row.get('benefits', {}).get('requirements', {}).get(kind, {}).get('cleared')
                             for kind in ('referral', 'authorization')) for row in lines):
            amounts = [arrival_collection({'complete': False, 'lines': [row]}, benefits, review) for row in lines]
            if all(row['status'] == 'copay_only' for row in amounts) and len({row['verified_copay_cents'] for row in amounts}) == 1:
                return {**amounts[0], 'reason': 'The same verified office-visit copay applies to every anticipated E/M level. ' + amounts[0]['reason']}
    if visit_copay is None and (price.get('conditional') or price.get('mode') == 'options' or (price.get('mode') == 'alternatives' and not same_alternative_total)):
        result['estimated_cents'] = price.get('patient_max_cents')
        result['reason'] = 'This is a planning amount. Confirm the services and resolve benefit or approval conditions before collection.'
        return result
    office = [line for line in price.get('lines', []) if str(line.get('code')) in {str(n) for n in (*range(99202, 99206), *range(99212, 99216))}]
    result['verified_copay_cents'] = visit_copay
    if len(office) == 1 and result['verified_copay_cents'] is None:
        terms = office[0]['benefits']
        if (office[0].get('units') == 1 and not terms.get('requires_review') and not office[0].get('conditions')
                and terms.get('cost_share') == 'copay' and terms.get('deductible_applies') is False
                and terms.get('copay_period') in {'VISIT', '27', 'DAY', '7', 'EPISODE'}
                and terms.get('copay_cents') is not None and terms.get('oop_remaining_cents') is not None):
            if terms.get('separate_copay_limit') and type(terms.get('copay_remaining_cents')) is int:
                result['verified_copay_cents'] = min(terms['copay_cents'], terms['copay_remaining_cents'])
            elif not terms.get('separate_copay_limit'):
                result['verified_copay_cents'] = terms['copay_cents'] if terms['oop_remaining_cents'] > 0 else 0
    if not price.get('complete') and result['verified_copay_cents'] is None:
        return result
    payments = review.get('payments') or {}
    result['estimated_cents'] = price.get('patient_max_cents') if price.get('complete') else None
    amount = (result['verified_copay_cents'] if result['verified_copay_cents'] is not None
              else result['estimated_cents'])
    if payments.get('reference'):
        result['payments_received_cents'] = payments['amount_cents']
        if visit_copay is None:
            amount = max(0, amount - payments['amount_cents'])
    result.update(amount_cents=amount, status='estimate', reason=(
        'Copay, applicable deductible and coinsurance for this visit, less verified payments. Prior balances and non-covered charges are not included unless separately verified.' if payments.get('reference') else
        'Copay, applicable deductible and coinsurance for this visit, before payments or credits. Check the clinic ledger for prior balances and amounts already collected; those values were not returned.'))
    if visit_copay is not None:
        result.update(status='copay_only', basis='office_copay' if office or not price.get('lines') else 'diagnostic_day_copay',
                      reason='Collect the full visit copay once. Other cost sharing follows the processed claim.')
    elif result['verified_copay_cents'] is not None:
        result.update(status='copay_only', basis='office_copay' if office else 'diagnostic_day_copay', reason='Collect the verified visit copay once. Additional deductible and coinsurance remain for estimation or post-adjudication billing. ' +
                      ('Verified payments have been subtracted.' if payments.get('reference') else 'Before payments or credits; check the clinic ledger.'))
    return result


def planning_estimate(price: dict, benefits: dict, comparison: dict) -> dict | None:
    """A conditional planning result never authorizes collection or clears evidence."""
    lines = price.get('lines') or []
    if (not lines or benefits.get('active') is not True or benefits.get('has_secondary')
            or benefits.get('network_status') == 'out_of_network'
            or benefits.get('service_date_matches') is False or price.get('service_issues')
            or (not identity.patient_benefits_bound(comparison) and not
                (comparison.get('status') == 'review' and identity.name_difference_only(comparison)))
            or any('evidence' in r.lower() or 'date' in r.lower() for r in benefits.get('review_reasons', []))
            or any('needs mapping' in line.get('benefit_basis', '') for line in lines)
            or any(requirement.get('status') in {'denied', 'expired', 'pending'}
                   for line in lines for requirement in line.get('benefits', {}).get('requirements', {}).values())):
        return None
    assumptions = []
    if comparison.get('status') == 'review':
        assumptions.append('Calculated using the returned patient coverage. eCW and payer patient names differ; both are retained for billing.')
    if benefits.get('network_status') != 'in_network':
        assumptions.append('The provider and visit location participate in this plan’s network.')
    assumptions.append('The selected services are covered and any required referral or authorization is in place.')
    if benefits.get('network_status') == 'in_network' and all(line.get('units') and line['benefits'].get('active') is True
           and line['benefits'].get('network_status') != 'out_of_network'
           and (line['benefits'].get('oop_remaining_cents') == 0 or
                line['benefits'].get('family_oop_zero_applies'))
           and not line['benefits'].get('separate_copay_limit')
           and line['benefits'].get('service_date_matches') is not False
           and not line['benefits'].get('has_secondary')
           and not any('limit' in r.lower() or 'date' in r.lower() for r in line['benefits'].get('review_reasons', []))
           for line in lines):
        family = any(line['benefits'].get('family_oop_zero_applies') for line in lines)
        if family:
            assumptions.append('The payer reports $0 remaining on the family in-network out-of-pocket limit for these services; individual balances remain separate.')
        return {'amount_cents': 0, 'collectable': False, 'basis': 'out_of_pocket_limit',
                'explanation': 'The payer reports $0 remaining on the applicable in-network out-of-pocket limit. Under the assumptions below, the selected covered services have an estimated patient cost of $0.',
                'assumptions': assumptions}
    if (price.get('complete') and price.get('patient_min_cents') is not None
            and price.get('patient_max_cents') is not None):
        minimum, maximum = price['patient_min_cents'], price['patient_max_cents']
        return {'amount_cents': minimum if minimum == maximum else None,
                'min_cents': minimum, 'max_cents': maximum,
                'collectable': False, 'basis': 'conditional_services',
                'explanation': ('Estimated patient responsibility across mutually exclusive service alternatives.'
                                if price.get('mode') == 'alternatives' else
                                'Estimated patient responsibility for the selected services, before payments and credits.'),
                'assumptions': assumptions}
    return None


def combined_emg_plan(result: dict, review: dict | None = None) -> dict | None:
    """Show one sourced office copay plus diagnostic coinsurance as a planning scenario."""
    benefits, price = result.get('benefits') or {}, result.get('price_range') or {}
    lines = price.get('lines') or []
    identity_check = result.get('identity') or benefits.get('identity') or {}
    if (result.get('payment_mode') == 'cash' or result.get('established_for_planning') is not True
            or result.get('separate_em_planned') is not True
            or result.get('refresh_requires_selection') is True
            or not identity.patient_plan_applies(benefits, identity_check, str(result.get('service_date') or ''))
            or not verified_in_network(benefits) or benefits.get('has_secondary')
            or benefits.get('network_conflict') or benefits.get('source_errors')
            or (result.get('recovery') or {}).get('reason_code') in {'multiple_active_policies', 'same_policy_evidence_conflict'}
            or (result.get('collection_guidance') or {}).get('basis') in {'qmb_protection', 'out_of_pocket_limit'}
            or price.get('mode') != 'services' or price.get('complete') is True
            or price.get('service_issues') or len(lines) < 3
            or benefits.get('oop_remaining_cents') is not None
            or type(benefits.get('deductible_remaining_cents')) is int and benefits['deductible_remaining_cents'] > 0):
        return None
    office = [line for line in lines if line.get('code') == '99213']
    diagnostic = [line for line in lines if line.get('code') in cpt_rules.NCS_CODES | cpt_rules.EMG_ADD_ONS]
    if (len(office) != 1 or len(diagnostic) != len(lines) - 1
            or not any(line.get('code') in cpt_rules.NCS_CODES for line in diagnostic)
            or not any(line.get('code') in cpt_rules.EMG_ADD_ONS for line in diagnostic)
            or {line.get('id') for line in lines} != set(result.get('selected_ids') or [])):
        return None
    for line in lines:
        terms = line.get('benefits') or {}
        if (line.get('allowed_basis') != 'clinic_contract'
                or (line.get('rate_resolution') or {}).get('status') != 'RESOLVED'
                or type(line.get('allowed_cents')) is not int or line['allowed_cents'] <= 0
                or line.get('units') != 1
                or terms.get('active') is not True or terms.get('network_status') != 'in_network'
                or terms.get('service_date_matches') is False or terms.get('source_errors')
                or terms.get('has_secondary') or terms.get('oop_remaining_cents') is not None
                or type(terms.get('deductible_remaining_cents')) is int and terms['deductible_remaining_cents'] > 0):
            return None
    office_terms = office[0]['benefits']
    copay = office_terms.get('copay_cents')
    if (office[0]['units'] != 1 or type(copay) is not int or not 0 <= copay <= office[0]['allowed_cents']
            or not office_terms.get('copay_id')
            or office_terms.get('deductible_applies') is True and office_terms.get('deductible_remaining_cents') != 0
            or office_terms.get('coinsurance_percent') not in {None, '0', '0.0', '0.00'}):
        return None
    percentages = {str((line.get('benefits') or {}).get('coinsurance_percent')) for line in diagnostic}
    if len(percentages) != 1 or any((line.get('benefits') or {}).get('coinsurance_id') is None
                                or (line.get('benefits') or {}).get('copay_cents') not in {None, 0}
                                for line in diagnostic):
        return None
    try:
        percent = Decimal(percentages.pop())
    except (InvalidOperation, TypeError):
        return None
    if not percent.is_finite() or not 0 <= percent <= 100:
        return None
    diagnostic_total = sum(line['allowed_cents'] for line in diagnostic)
    coinsurance = sum(int((Decimal(line['allowed_cents']) * percent / 100).quantize(
        Decimal('1'), rounding=ROUND_HALF_UP)) for line in diagnostic)
    share = copay + coinsurance
    payments = (review or {}).get('payments') or {}
    paid = payments.get('amount_cents') if payments.get('reference') and type(payments.get('amount_cents')) is int else 0
    return {'amount_cents': max(0, share - paid), 'patient_share_cents': share,
            'office_copay_cents': copay, 'diagnostic_allowed_cents': diagnostic_total,
            'diagnostic_coinsurance_cents': coinsurance, 'coinsurance_percent': str(percent),
            'total_allowed_cents': office[0]['allowed_cents'] + diagnostic_total,
            'payments_cents': paid, 'basis': 'office_copay_plus_emg_coinsurance',
            'assumptions': ['No additional diagnostic deductible is applied when its remaining balance is not returned.',
                            'No out-of-pocket reduction is applied when the remaining balance is not returned.',
                            'A separately documented established-patient office assessment is performed.']}
