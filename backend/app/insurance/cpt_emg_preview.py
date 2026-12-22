"""Provisional cost planning for explicitly booked, otherwise unspecified EMG visits."""
import re

from app.insurance import cpt_policy, visit_estimate


def generic_booking(inputs: dict) -> bool:
    """An appointment label can establish testing intent without establishing extent."""
    if not visit_estimate.is_emg_visit(inputs) or inputs.get('diagnoses'):
        return False
    reason = str(inputs.get('reason') or '').strip()
    labels = [part.strip() for part in reason.split(';') if part.strip()]
    if not labels:
        labels = [str(inputs.get('appointment_type') or '')]
    return all(re.fullmatch(
        r'(?:reason:\s*|visit type:\s*)?(?:emg(?:\s*/\s*ncs)?|electromyography)(?:\s+visit)?',
        label, re.I) for label in labels)


def unselected(inputs: dict, by_code: dict, model_failed: bool) -> tuple:
    """Use a bounded, editable estimate if the model cannot choose a diagnostic plan."""
    if generic_booking(inputs):
        nerve = next((code for code in ('95908', '95907', '95909', '95910', '95911', '95912', '95913')
                      if code in by_code), None)
        muscle = next((code for code in ('95885', '95886') if code in by_code), None)
        if nerve and muscle:
            return ([{'code': nerve, 'units': 1}, {'code': muscle, 'units': 1}],
                    'Provisional booked EMG/NCS complexity for cost estimation.',
                    'appointment', [
                        f'CPT {nerve} assumes its published nerve-study range for this estimate.',
                        f'CPT {muscle} assumes one extremity. The proposed testing scope is editable and final codes follow performed services.',
                    ])
    return ([], 'The CPT suggestion model could not complete; retry the suggestion.' if model_failed
            else 'The documented EMG visit did not support a CPT proposal.',
            'unavailable' if model_failed else 'appointment', [])


def project_saved(result: dict, case: dict, practice_id: str) -> bool:
    """Give an older unedited estimate a deterministic preview while the LLM refresh is scheduled."""
    context = case.get('previsit_context') or {}
    inputs = context.get('inputs') or {}
    plan = result.get('service_plan') or {}
    review = case.get('visit_review') or {}
    if (not result.get('appointment_id') or result.get('payment_mode') != 'insurance'
            or result.get('eligibility_request_state') != 'complete'
            or result.get('selected_ids') or 'selected_ids' in review
            or plan.get('kind') != 'emg_ncs' or plan.get('recommended_ids')
            or plan.get('selection_source') == 'clinician' or review.get('emg_required') is False
            or (result.get('price_range') or {}).get('mode') != 'alternatives'
            or not generic_booking(inputs)):
        return False
    try:
        policy = cpt_policy.load(practice_id)
    except cpt_policy.PolicyUnavailable:
        return False
    available = {row['code']: row for row in result.get('available_codes') or []
                 if cpt_policy.allowed(policy, row['code'])}
    proposed, basis, method, assumptions = unselected(inputs, available, True)
    if not proposed:
        return False
    chosen = [{**available[row['code']], 'units': row['units'], 'confirmed': False,
               'source': 'Anticipated service from appointment'} for row in proposed]
    ids = [row['id'] for row in chosen]
    units = {row['id']: row['units'] for row in chosen}
    result['service_plan'] = {**plan, 'recommended_ids': ids, 'recommended_units': units,
        'recommendation_basis': basis, 'method': method, 'assumptions': assumptions,
        'selection_source': 'suggested', 'llm_replan_required': True}
    result.update(codes=chosen, selected_ids=ids, selected_service_count=len(ids), service_selection_status='preview')
    result['available_codes'] = [{**row, 'units': units.get(row['id'], row.get('units'))}
                                 for row in result.get('available_codes') or []]
    result.pop('provisional_scenario', None)
    return True
