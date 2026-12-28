"""Resolve a booked card discrepancy against the independently checked eCW policy."""
from app.api.routers import commercial_estimator as _api
from app.insurance.identity import birth_date, generic_plan_label, normalized, patient_plan_applies

# Stedi's Blue Cross Texas trading-partner ID and returned payer identifier.
_PAYER_RESPONSE_IDS = {'QDTRP': {'84980'}, 'KMQTZ': {'87726'}}


def confirm_booked_ecw_policy(result: dict, payload: dict, inputs: dict, source: dict,
                              payer_id: str) -> bool:
    check = result.get('card_check') or {}
    if (check.get('status') != 'conflict' or check.get('conflicts') != ['member_id']
            or check.get('differences') or check.get('alternative_supported')
            or check.get('reference_only')):
        return False
    coverage = _api._coverage_snapshot(inputs, source)
    day = inputs.get('service_date')
    if (not coverage.get('appointment_id') or coverage['appointment_id'] != result.get('appointment_id')
            or not day or day != result.get('service_date')
            or coverage.get('active_coverages') != 1 or coverage.get('other_active_coverage')
            or not coverage.get('patient_id') or not coverage.get('coverage_id')
            or coverage.get('relationship') not in {'18', 'self'}
            or not payer_id or str(payload.get('payerId') or '').upper()
            not in {payer_id, *_PAYER_RESPONSE_IDS.get(payer_id, ())}
            or payload.get('_ecw_response') or payload.get('dependent') or payload.get('dependents')
            or _api.commercial.eligibility_errors(payload)):
        return False

    benefits = result.get('benefits') or {}
    if (not patient_plan_applies(benefits, benefits.get('identity'), day)
            or benefits.get('has_secondary') or benefits.get('source_errors')):
        return False
    rendering = source.get('rendering_provider') or {}
    expected_npi = ((rendering.get('npi') or (inputs.get('rendering_provider') or {}).get('npi'))
                    if rendering.get('first_name') and rendering.get('last_name')
                    else (source.get('billing_provider') or {}).get('npi'))
    person = _api.commercial.payer_person(payload.get('subscriber') or {})
    dob = birth_date(coverage.get('patient_birth_date'))
    member = str(coverage.get('member_id') or '').strip().upper()
    if (not expected_npi or str((payload.get('provider') or {}).get('npi') or '') != str(expected_npi)
            or not member or str(person.get('memberId') or '').strip().upper() != member
            or not dob or birth_date(person.get('dateOfBirth')) != dob
            or not all(normalized(coverage.get(key)) and normalized(person.get(field)) == normalized(coverage[key])
                       for field, key in (('firstName', 'patient_first'), ('lastName', 'patient_last')))):
        return False

    plan = _api.commercial.plan_details(payload)
    if any(coverage.get(key) and plan.get(key) and normalized(coverage[key]) != normalized(plan[key])
           for key in ('group_number', 'plan_number')):
        return False
    names = {normalized(name) for name in plan.get('names') or [] if not generic_plan_label(name)}
    if len(names) > 1 or (names and not generic_plan_label(coverage.get('plan'))
                         and normalized(coverage['plan']) not in names):
        return False
    if payer_id == 'KMQTZ' and not _api.commercial.is_united_healthcare_payer(result):
        return False
    check.update(status='payer_verified', verified_policy_source='ecw',
                 resolved_conflicts=check['conflicts'], conflicts=[])
    return True


def refresh_saved_booked_ecw_policy(result: dict, case: dict) -> bool:
    """Use the original completed 271 without sending another transaction."""
    if ((result.get('card_check') or {}).get('status') != 'conflict'
            or (case.get('previsit') or {}).get('request_state') != 'complete'
            or not case.get('previsit_raw_object_key') or not case.get('previsit_raw_sha256')):
        return False
    context = case['previsit_context']
    try:
        raw = _api.object_store.get_object_bytes(case['previsit_raw_object_key'])
        if _api.hashlib.sha256(raw).hexdigest() != case['previsit_raw_sha256']:
            return False
        payload = _api.json.loads(raw)
        return confirm_booked_ecw_policy(result, payload, context['inputs'], context['source'],
                                         str(context.get('payer_id') or ''))
    except Exception:
        # A saved case can still show a check-in hold if evidence cannot be read.
        return False
