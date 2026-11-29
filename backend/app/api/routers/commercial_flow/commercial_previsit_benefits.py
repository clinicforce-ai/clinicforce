"""Build payer benefit evidence for one saved commercial visit."""
from app.api.routers import commercial_estimator as _api
from app.api.routers.commercial_flow.commercial_previsit_service_scope import retain_incomplete_service_evidence
from app.insurance.identity import patient_benefits_bound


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
