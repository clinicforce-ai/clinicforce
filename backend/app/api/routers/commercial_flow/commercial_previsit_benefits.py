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


def _subscriber_reference_only(row: dict) -> bool:
    """An inactive plan's subscriber identifier alone supplies no other payer or coverage."""
    entities = row.get('benefitsRelatedEntities') or []
    return (len(entities) == 1 and entities[0].get('entityIdentifier') == 'Insured or Subscriber'
            and entities[0].get('entityType') == 'Person' and entities[0].get('entityIdentification') == 'MI'
            and bool(entities[0].get('entityIdentificationValue'))
            and not set(entities[0]) - {'entityIdentifier', 'entityType', 'entityIdentification', 'entityIdentificationValue'}
            and not set(row) - {'code', 'name', 'benefitsRelatedEntities', 'evidence_path'})


def project_expired_cigna_discovery(result: dict, case: dict, practice_id: str | None = None) -> None:
    """Use a completed inactive search for the booked visit, never for insured benefits."""
    context = case['previsit_context']
    inputs, source = context.get('inputs') or {}, context.get('source') or {}
    recovery = result.get('recovery') or {}
    saved = case.get('previsit_discovery') or {}
    day = result.get('service_date')
    if (result.get('nmct_fixed_office_copay_advance_enabled') is not True
            or result.get('payment_mode') != 'insurance' or result.get('eligibility_timing')
            or not day or day != inputs.get('service_date')
            or context.get('payer_id') not in {'HGJLR', '62308'}
            or str(source.get('payer') or '').casefold() != 'cigna'
            or source.get('active_coverages') != 1 or not source.get('coverage_id')
            or inputs.get('relationship') not in {'self', '18'}
            or case.get('previsit', {}).get('request_state') != 'rejected'
            or (result.get('eligibility_failure') or {}).get('codes') != ['72']
            or (result.get('benefits') or {}).get('active') is not None
            or (result.get('reference_benefits') or {}).get('active') is True
            or (result.get('card_check') or {}).get('status') in {'conflict', 'multiple_cards', 'mismatch'}
            or recovery.get('state') != 'complete' or recovery.get('exhausted') is not True
            or recovery.get('outcome') != 'review_needed' or recovery.get('active_policy_count') != 0
            or saved.get('context_token') != context.get('context_token')
            or saved.get('identity_binding') != _api._recovery_binding(inputs, source)
            or not saved.get('raw_object_key') or not saved.get('checked_at')):
        return
    try:
        payload = _api.json.loads(_api.object_store.get_object_bytes(saved['raw_object_key']))
        items = payload.get('items') or []
        if (payload.get('status') != 'COMPLETE' or payload.get('errors') or not items
                or payload.get('discoveryId') != saved.get('discovery_id')
                or len(items) != recovery.get('raw_candidate_count')
                or len(items) != recovery.get('retained_candidate_count')
                or payload.get('coveragesFound') != len(items)):
            return
        matched = []
        for item in items:
            identity = _api.stedi_discovery.candidate_identity(item, inputs)
            if not identity or identity['surname_typo'] or identity['relationship'] != 'self':
                return
            coverage = _api.commercial.coverage_evidence(item, day)
            if (coverage['reported_status'] != 'INACTIVE' or coverage['status'] not in {'INACTIVE', 'EXPIRED'}
                    or any(row.get('code') in {'1', '2', '3', '4', '5', 'V'}
                           or row.get('code') == 'R' and not _subscriber_reference_only(row)
                           for row in _stedi_entries(item))
                    or _api.stedi_discovery.active_medical(item, inputs, '98')):
                return
            if item.get('payerId') in {'HGJLR', '62308'}:
                matched.append(item)
        if len(matched) != 1:
            return
        item = matched[0]
        policy = _api._discovered_coverage(inputs, source, item)
        if (not policy.get('group_number') or inputs.get('group_number')
                and inputs['group_number'] != policy['group_number']):
            return
        benefits = _api._previsit_benefits(item, policy, day, ['98', '30'], inputs=inputs, source=source)
    except (KeyError, ValueError, TypeError, AttributeError, OSError, _api.HTTPException):
        return
    evidence = benefits.get('coverage_evidence') or {}
    if (benefits.get('active') is not False or evidence.get('status') != 'EXPIRED'
            or evidence.get('reported_status') != 'INACTIVE' or not evidence.get('end')
            or evidence['end'] >= day or benefits.get('coverage_status_conflict')
            or benefits.get('coverage_dates_invalid') or benefits.get('source_errors')
            or benefits.get('has_secondary') or not patient_benefits_bound(benefits.get('identity'))):
        return
    result.update(benefits=benefits, identity=benefits['identity'], checked_at=saved['checked_at'],
                  benefit_source='Stedi discovery', coverage_status='EXPIRED')
    result.setdefault('insurance_details', {}).update(
        member_id=policy['member_id'], ecw_member_id=inputs.get('member_id'), group_number=policy['group_number'],
        member_source='Stedi discovery', group_source='Stedi discovery')
    result.setdefault('plan_details', {})['stedi'] = _api.commercial.plan_details(item)
    result['plan'] = (result['plan_details']['stedi'].get('names') or [None])[0]
    recovery.update(coverage_status='EXPIRED', outcome='inactive', reason_code='expired_policy',
                    message=f'Cigna coverage ended {evidence["end"]}. No active replacement was found.')
    failure = result['eligibility_failure']
    result['issues'] = [issue for issue in result.get('issues') or []
                        if issue != f"{failure.get('title')}. {failure.get('action')}"
                        and not issue.startswith('Clinic pricing:')]
    for key in ('eligibility_failure', 'eligibility_error', 'temporary_rate_reference'):
        result.pop(key, None)
    if practice_id:
        schedule = _api.practice_prices.current(practice_id, day)
        if schedule and result.get('available_codes'):
            _api.practice_prices.apply(result, schedule, case.get('visit_review'))
        else:
            result['price_range']['cash_complete'] = False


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


def verified_hmo_limit(result: dict, fresh: dict, inputs: dict) -> bool:
    """Only rebind an existing quarantined balance for the original member and visit."""
    matched = fresh.get('identity') or {}
    return bool(fresh.get('oop_id') in result['benefits']['oop_quarantined_ids']
                and fresh.get('oop_remaining_cents') is not None and not fresh.get('oop_remaining_conflict_ids')
                and fresh.get('active') is True and fresh.get('service_date_matches') is not False
                and not fresh.get('has_secondary') and not fresh.get('coverage_status_conflict')
                and not fresh.get('coverage_dates_invalid') and not fresh.get('source_errors')
                and patient_benefits_bound(matched) and matched.get('binding')
                and matched['binding'] == (result.get('identity') or {}).get('binding')
                and inputs.get('service_date') == result.get('service_date'))
