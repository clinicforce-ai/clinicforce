"""Refresh an older identity review from its retained Stedi response."""
from __future__ import annotations

from app.api.routers import commercial_estimator as _api
from app.api.routers.commercial_flow.commercial_previsit_finish import _stedi_display_policy
from app.insurance.identity import patient_benefits_bound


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
