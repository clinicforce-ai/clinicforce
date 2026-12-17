"""Build payer benefit evidence for one saved commercial visit."""
from app.api.routers import commercial_estimator as _api
from app.api.routers.commercial_flow.commercial_previsit_service_scope import retain_incomplete_service_evidence
from app.insurance.identity import patient_benefits_bound, patient_plan_applies
from app.insurance.stedi_benefits.fields import _stedi_entries
from app.insurance.stedi_benefits.payer_order import other_payer_applies


def case_benefits(payload: dict, inputs: dict, source: dict, case: dict) -> dict:
    coverage = _api._coverage_snapshot(inputs, source)
    recovery = case.get('previsit_discovery') or {}
    recovered = (recovery.get('outcome') == 'recovered' and recovery.get('identity_binding') == _api._recovery_binding(inputs, source)
                 and recovery.get('verified_coverage'))
    if recovered:
        coverage.update(recovery['verified_coverage'])
        if source.get('active_coverages', 0) > 1:
            coverage['other_active_coverage'] = True
    requested = ((case.get('previsit') or {}).get('requested_service_types')
                 if payload.get('_service_payloads') else None) or _api._previsit_service_types(inputs)
    benefits = _api._previsit_benefits(payload, coverage, inputs['service_date'], requested, inputs=inputs, source=source)
    if recovered:
        benefits['normalization_notes'].append('Coverage was selected from Stedi discovery for this estimate. eCW was not changed.')
    return retain_incomplete_service_evidence(benefits, case)


def refresh_expired_other_payer(benefits: dict, payload: dict, case: dict, source: dict) -> None:
    """Recheck a stored additional-coverage blocker against the protected response."""
    inputs = case['previsit_context']['inputs']
    day = inputs.get('service_date')
    cob = case.get('previsit_cob') or {}
    summary = cob.get('summary') or {}
    expired = [row['evidence_path'] for row in _stedi_entries(payload)
               if row.get('code') == 'R' and not other_payer_applies(row, day)]
    if (not benefits.get('has_secondary') or not expired or source.get('active_coverages') != 1
            or case.get('previsit', {}).get('request_state') != 'complete'
            or cob.get('state') in {'pending', 'indeterminate'}
            or summary.get('coverage_overlap') or summary.get('benefit_overlap') or summary.get('payer_roles')):
        return
    fresh = case_benefits(payload, inputs, source, case)
    binding = (benefits.get('identity') or {}).get('binding')
    if (not binding or binding != (fresh.get('identity') or {}).get('binding')
            or fresh.get('active') is not True or fresh.get('has_secondary') is not False
            or fresh.get('source_errors') or fresh.get('coverage_status_conflict')
            or fresh.get('coverage_dates_invalid') or fresh.get('service_date_matches') is False):
        return
    reason = 'Confirm which plan pays first and how additional coverage applies.'
    other_reasons = [item for item in (benefits.get('review_reasons') or []) if item != reason]
    benefits.update(has_secondary=False, expired_other_payer_ids=expired,
                    review_reasons=other_reasons, requires_review=bool(other_reasons))


def refresh_saved_bluecard_office_benefits(result: dict, case: dict) -> bool:
    """Reparse the retained 271 for a previously missed BlueCard office status."""
    context = case.get('previsit_context') or {}
    inputs, source = context.get('inputs') or {}, context.get('source') or {}
    plan = ((result.get('plan_details') or {}).get('stedi') or {})
    old = result.get('benefits') or {}
    identity = result.get('identity') or {}
    codes = result.get('codes') or []
    if (plan.get('names') != ['EXCELLUS BLUE PPO SIGNATURE DEDUCTIBLE 3']
            or old.get('active') is True or old.get('active') is False
            or source.get('active_coverages') != 1
            or identity.get('status') != 'matched' or not identity.get('binding')
            or len(codes) != 1 or codes[0].get('code') != '99203'
            or codes[0].get('units') != 1 or codes[0].get('modifiers')
            or inputs.get('service_date') != result.get('service_date')
            or case.get('previsit', {}).get('request_state') != 'complete'
            or not case.get('previsit_raw_object_key')
            or not case.get('previsit_raw_sha256')):
        return False
    try:
        raw = _api.object_store.get_object_bytes(case['previsit_raw_object_key'])
        if _api.hashlib.sha256(raw).hexdigest() != case['previsit_raw_sha256']:
            return False
        payload = _api.json.loads(raw)
        if payload.get('_ecw_response'):
            return False
        fresh = case_benefits(payload, inputs, source, case)
    except Exception:
        return False
    matched = fresh.get('identity') or {}
    if (fresh.get('active') is not True
            or fresh.get('service_date_matches') is False
            or fresh.get('source_errors') or fresh.get('coverage_status_conflict')
            or fresh.get('coverage_dates_invalid')
            or matched.get('status') != 'matched'
            or matched.get('binding') != identity['binding']
            or not patient_benefits_bound(matched)
            or not patient_plan_applies(fresh, matched, inputs['service_date'])):
        return False
    result['benefits'] = fresh
    result['identity'] = matched
    result['ecw_active_coverage_count'] = 1
    return True


def refresh_saved_expired_inactive_coverage(result: dict, case: dict) -> None:
    """Reclassify a legacy date/status conflict from its verified saved 271."""
    old = result.get('benefits') or {}
    evidence = old.get('coverage_evidence') or {}
    visit_date = result.get('service_date')
    if (not old.get('coverage_status_conflict') or evidence.get('reported_status') != 'INACTIVE'
            or not evidence.get('end') or not visit_date or evidence['end'] >= visit_date
            or case.get('previsit', {}).get('request_state') != 'complete'
            or not case.get('previsit_raw_object_key') or not case.get('previsit_raw_sha256')):
        return
    try:
        raw = _api.object_store.get_object_bytes(case['previsit_raw_object_key'])
        if _api.hashlib.sha256(raw).hexdigest() != case['previsit_raw_sha256']:
            return
        context = case.get('previsit_context') or {}
        inputs = context.get('inputs') or {}
        fresh = case_benefits(_api.json.loads(raw), inputs, context.get('source') or {}, case)
    except Exception:
        return
    current = fresh.get('coverage_evidence') or {}
    member = fresh.get('identity') or {}
    if (fresh.get('active') is not False or fresh.get('coverage_status_conflict')
            or current.get('status') != 'INACTIVE' or current.get('end') != evidence['end']
            or not patient_benefits_bound(member)):
        return
    result['benefits'] = fresh
    result['identity'] = member
    price = result.get('price_range') or {}
    price.update(complete=False, patient_min_cents=None, patient_max_cents=None,
                 plan_min_cents=None, plan_max_cents=None)
    for line in price.get('lines') or []:
        line['calculation'] = None
