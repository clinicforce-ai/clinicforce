"""Refresh an older identity review from its retained Stedi response."""
from __future__ import annotations

from app.api.routers import commercial_estimator as _api
from app.api.routers.commercial_flow.commercial_previsit_finish import _stedi_display_policy
from app.insurance.identity import patient_benefits_bound
from app.insurance import aetna_fees, identity as insurance_identity


def refresh_saved_stedi_identity(result: dict, case: dict) -> bool:
    """Apply the current Stedi identity rule to a verified saved payer response."""
    old = result.get('identity') or {}
    if (old.get('status') != 'review'
            or case.get('previsit', {}).get('request_state') != 'complete'
            or not case.get('previsit_raw_object_key') or not case.get('previsit_raw_sha256')):
        return False
    try:
        raw = _api.object_store.get_object_bytes(case['previsit_raw_object_key'])
        if _api.hashlib.sha256(raw).hexdigest() != case['previsit_raw_sha256']:
            return False
        payload = _api.json.loads(raw)
        if payload.get('_ecw_response'):
            return False
        context = case.get('previsit_context') or {}
        fresh = _api._case_benefits(payload, context.get('inputs') or {},
                                    context.get('source') or {}, case)
    except Exception:
        return False
    if (fresh.get('active') is not True or fresh.get('source_errors')
            or not patient_benefits_bound(fresh.get('identity'))):
        return False
    result['benefits'] = fresh
    result['identity'] = fresh['identity']
    _stedi_display_policy(result, payload, (result.get('plan_details') or {}).get('stedi') or {})
    return True


def refresh_saved_aetna_identity(result: dict, case: dict) -> None:
    """Rebind a narrow legacy review from the hash-verified saved Aetna 271."""
    context = case.get('previsit_context') or {}
    inputs = context.get('inputs') or {}
    benefits = result.get('benefits') or {}
    old = result.get('identity') or benefits.get('identity') or {}
    plan = ((result.get('plan_details') or {}).get('stedi') or {})
    if (not aetna_fees.is_aetna_payer(str(result.get('payer') or ''))
            or plan.get('names') != ['Aetna Medicare Value Plus (PPO)']
            or plan.get('group_number') != '000003-TX'
            or plan.get('plan_number') != '000003-TX000083'
            or old.get('status') != 'review' or not old.get('binding')
            or benefits.get('active') is not True or benefits.get('source_errors')
            or benefits.get('coverage_status_conflict')
            or case.get('previsit', {}).get('request_state') != 'complete'
            or result.get('service_date') != inputs.get('service_date')
            or not case.get('previsit_raw_object_key') or not case.get('previsit_raw_sha256')):
        return
    try:
        raw = _api.object_store.get_object_bytes(case['previsit_raw_object_key'])
        if _api.hashlib.sha256(raw).hexdigest() != case['previsit_raw_sha256']:
            return
        payload = _api.json.loads(raw)
        if str(payload.get('payerId') or '').upper() not in {'60054', 'HPQRS'}:
            return
        fresh = insurance_identity.compare(payload, _api._coverage_snapshot(inputs, context.get('source') or {}))
    except Exception:
        return
    if (fresh.get('status') != 'warning' or fresh.get('reconciliation_rule') != 'aetna_payer_demographics'
            or fresh.get('binding') != old['binding']):
        return
    result['identity'] = fresh
    benefits['identity'] = fresh
