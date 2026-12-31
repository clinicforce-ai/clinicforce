"""Reuse a compatible saved previsit case without repeating payer activity."""
from __future__ import annotations

from copy import deepcopy
from types import ModuleType

from app.insurance import stedi_correction
from .commercial_previsit_correction import corrected_bodies, saved_correction
from app.api.routers.commercial_flow.commercial_previsit_requirements import check_cpt_authorization
from app.api.routers.commercial_flow.commercial_previsit_tpa import administrator_route, check_administrator


SAVED_RESPONSE_UNAVAILABLE = ('The protected saved payer response could not be reopened. '
                              'These saved benefit terms are for review only. Rerun the payer check before collection.')


async def saved_visit_cases(api: ModuleType, session: dict) -> list[dict]:
    workflows = list(((session.get('intake') or {}).get('workflows') or {}).values())
    return await api.run_in_threadpool(
        api.store.get_cases, workflows, session['patient_id'], session['share_manifest_id'], **api._scope(session)
    ) if workflows else []


def saved_visit_review_date(cases: list[dict], appointment_id: str) -> str | None:
    dates = {
        (row.get('previsit_context') or {}).get('inputs', {}).get('service_date')
        for row in cases
        if row.get('source_mode') == 'commercial_previsit'
        and (row.get('previsit_context') or {}).get('source', {}).get('appointment_id') == appointment_id
        and (row.get('previsit_context') or {}).get('inputs', {}).get('service_date')
    }
    return next(iter(dates)) if len(dates) == 1 else None


def saved_policy_supports_card(api: ModuleType, cases: list[dict], card: dict,
                               inputs: dict, source: dict) -> bool:
    """An old bound 271 may justify a fresh card-directed check, never reuse."""
    fields = card.get('fields') or {}
    if (card.get('status') != 'read' or card.get('reference_only') or card.get('count') not in {1, 2}
            or not all(fields.get(key) for key in ('member_id', 'group_number', 'payer'))
            or not source.get('appointment_id') or not inputs.get('service_date')
            or not api.stedi_discovery.card_candidate(fields, inputs, source)):
        return False
    normalize = api.stedi_discovery.normalized
    matches = []
    for case in cases:
        context = case.get('previsit_context') or {}
        prior = context.get('result') or {}
        details = prior.get('insurance_details') or {}
        member = (details.get('payer_subscriber') or {}).get('memberId') or details.get('member_id')
        group = ((prior.get('plan_details') or {}).get('stedi') or {}).get('group_number')
        payer = (prior.get('stedi_payer') or {}).get('name') or prior.get('payer')
        if (case.get('source_mode') == 'commercial_previsit'
                and (case.get('previsit') or {}).get('request_state') == 'complete'
                and case.get('previsit_raw_object_key')
                and (context.get('source') or {}).get('appointment_id') == source.get('appointment_id')
                and (context.get('inputs') or {}).get('service_date') == inputs.get('service_date')
                and (prior.get('benefits') or {}).get('active') is True
                and (prior.get('benefits') or {}).get('service_date_matches') is not False
                and api.insurance_identity.patient_benefits_bound(prior.get('identity'))
                and normalize(member) == normalize(fields.get('member_id'))
                and normalize(group) == normalize(fields.get('group_number'))
                and payer and fields.get('payer')
                and (normalize(fields['payer']) == normalize(payer)
                     or api.stedi_payers._same_name(fields['payer'], payer, []))):
            matches.append(case)
    return len(matches) == 1


def support_saved_card_conflict(api: ModuleType, cases: list[dict], card: dict,
                                card_check: dict, inputs: dict, source: dict) -> None:
    if (card_check['status'] == 'conflict' and not card_check.get('alternative_supported')
            and saved_policy_supports_card(api, cases, card, inputs, source)):
        card_check['alternative_supported'] = True
        card_check['saved_policy_support'] = 'prior_patient_bound_271_for_fresh_check'
        card_check['alternative_fingerprint'] = api.hashlib.sha256(
            api.json.dumps(card['fields'], sort_keys=True).encode()).hexdigest()


def telehealth_setting(api: ModuleType, value, inputs: dict, cases: list[dict], original_token: str):
    if value.telehealth_pos:
        return {'place_of_service': value.telehealth_pos, 'modality': value.telehealth_modality}, api._now()
    if not api.visit_estimate.is_telehealth(inputs):
        return None, None
    saved = []
    for case in cases:
        context = case.get('previsit_context') or {}
        source = context.get('source') or {}
        setting = (context.get('result') or {}).get('telehealth') or {}
        if (source.get('_telehealth_base_token') == original_token and source.get('_telehealth_confirmed_at')
                and setting.get('place_of_service') in {'10', '02'}
                and setting.get('modality') in {'audio_video', 'audio_only'}):
            saved.append((source['_telehealth_confirmed_at'], setting))
    saved.sort(key=lambda item: item[0], reverse=True)
    if saved and (len(saved) == 1 or saved[0][0] != saved[1][0]):
        return saved[0][1], saved[0][0]
    # A Televisit starts as a home audio-video visit unless an explicit or saved setting exists.
    return {'place_of_service': '10', 'modality': 'audio_video'}, api._now()


def restore_saved_telehealth(api: ModuleType, context: dict, inputs: dict, source: dict) -> dict:
    """Reapply a saved setting only when the underlying eCW visit still matches."""
    saved_source = context.get('source') or {}
    saved_inputs = context.get('inputs') or {}
    setting = (context.get('result') or {}).get('telehealth') or {}
    base_token = saved_source.get('_telehealth_base_token')
    if (not base_token or not saved_source.get('_telehealth_confirmed_at')
            or setting.get('place_of_service') not in {'10', '02'}
            or setting.get('modality') not in {'audio_video', 'audio_only'}
            or saved_inputs.get('place_of_service') != setting['place_of_service']
            or saved_inputs.get('telehealth_modality') != setting['modality']
            or api._visit_context_token(inputs, source) != base_token):
        return inputs
    inputs['place_of_service'] = setting['place_of_service']
    inputs['telehealth_modality'] = setting['modality']
    source['_telehealth_base_token'] = base_token
    source['_telehealth_confirmed_at'] = saved_source['_telehealth_confirmed_at']
    return inputs


async def telehealth_inquiry_coverage(api: ModuleType, cases: list[dict], inputs: dict,
                                     source: dict, original_token: str, payer_id: str,
                                     coverage: dict) -> dict:
    """Use only a fresh, same-visit payer-bound dependent identity for a new setting."""
    if coverage.get('active_coverages') != 1 or coverage.get('other_active_coverage') or not coverage.get('member_id'):
        return coverage
    candidates = []
    for case in cases:
        context, saved = case.get('previsit_context') or {}, case.get('previsit') or {}
        try:
            checked = api.datetime.fromisoformat(saved['checked_at'])
            fresh = checked <= api.datetime.now(api.timezone.utc) < checked + api.timedelta(hours=24)
        except (KeyError, TypeError, ValueError):
            fresh = False
        if not (fresh and context.get('context_token') == original_token
                and context.get('payer_id') == payer_id and saved.get('request_state') == 'complete'
                and case.get('previsit_raw_object_key')):
            continue
        try:
            raw = await api.run_in_threadpool(api.object_store.get_object_bytes, case['previsit_raw_object_key'])
            if case.get('previsit_raw_sha256') and api.hashlib.sha256(raw).hexdigest() != case['previsit_raw_sha256']:
                continue
            payload = api.json.loads(raw)
            benefits = api._previsit_benefits(payload, coverage, inputs['service_date'], inputs=inputs, source=source)
            identity = benefits.get('identity') or {}
            matched = api.stedi_discovery.candidate_identity(payload, inputs)
            if (matched and matched.get('relationship') == 'dependent'
                    and str((payload.get('provider') or {}).get('npi') or '')
                        == str((source.get('rendering_provider') or {}).get('npi') or '')
                    and bool((source.get('rendering_provider') or {}).get('npi'))
                    and api.insurance_identity.patient_plan_applies(benefits, identity, inputs['service_date'])
                    and api.insurance_identity.patient_benefits_bound(identity)
                    and all(not coverage.get(key) or not matched.get(key)
                            or api.insurance_identity.normalized(coverage[key]) == api.insurance_identity.normalized(matched[key])
                            for key in ('group_number', 'plan_number'))
                    and api.insurance_identity.normalized(matched.get('member_id')) == api.insurance_identity.normalized(coverage.get('member_id'))):
                candidates.append(api.stedi_discovery.discovered_coverage(coverage, inputs, payload))
        except Exception:
            continue
    return candidates[0] if len(candidates) == 1 else coverage


def retain_saved_group_binding(api: ModuleType, inputs: dict, card: dict, card_check: dict,
                               prior_cases: list[dict], original_token: str,
                               original_group: object) -> None:
    """A card-confirmed group already in the 271 need not create a new inquiry slot."""
    if (card.get('count') not in {1, 2} or card_check.get('status') != 'filled_missing'
            or card_check.get('fields_added') != ['group_number']):
        return
    group = str(inputs.get('group_number') or '')
    member = str((card.get('fields') or {}).get('member_id') or '')
    if not group or not member:
        return
    matches = []
    for case in prior_cases:
        saved = case.get('previsit') or {}
        context = case.get('previsit_context') or {}
        result = context.get('result') or {}
        try:
            checked = api.datetime.fromisoformat(saved['checked_at'])
            now = api.datetime.now(api.timezone.utc)
            fresh = checked <= now < checked + api.timedelta(hours=24)
        except (KeyError, TypeError, ValueError):
            fresh = False
        payer_member = ((result.get('insurance_details') or {}).get('payer_subscriber') or {}).get('memberId')
        payer_group = ((result.get('plan_details') or {}).get('stedi') or {}).get('group_number')
        card_payer = str((card.get('fields') or {}).get('payer') or '')
        saved_payer = str((result.get('stedi_payer') or {}).get('name') or result.get('payer') or '')
        payer_matches = not card_payer or bool(saved_payer and api.stedi_payers._same_name(card_payer, saved_payer, []))
        normalize = api.stedi_discovery.normalized
        if (saved.get('request_state') == 'complete' and fresh and case.get('previsit_raw_object_key')
                and context.get('context_token') == original_token
                and (result.get('benefits') or {}).get('active') is True
                and (result.get('benefits') or {}).get('service_date_matches') is not False
                and not (result.get('benefits') or {}).get('coverage_status_conflict')
                and api.insurance_identity.patient_benefits_bound(result.get('identity') or {})
                and payer_matches
                and normalize(member) == normalize(payer_member)
                and normalize(group) == normalize(payer_group)):
            matches.append(case)
    if len(matches) == 1:
        inputs['group_number'] = original_group
        card_check.update(status='read', fields_added=[])


def saved_benefits_for_review(saved: dict | None) -> dict | None:
    """Retain old terms as evidence without authorizing a new financial result."""
    if not isinstance(saved, dict) or not saved:
        return None
    benefits = deepcopy(saved)
    benefits['requires_review'] = True
    benefits['historical_only'] = True
    reasons = benefits.setdefault('review_reasons', [])
    if SAVED_RESPONSE_UNAVAILABLE not in reasons:
        reasons.append(SAVED_RESPONSE_UNAVAILABLE)
    errors = benefits.setdefault('source_errors', [])
    if not any(row.get('kind') == 'saved_raw_unavailable' for row in errors if isinstance(row, dict)):
        errors.append({'path': 'saved_payer_response', 'kind': 'saved_raw_unavailable',
                       'message': SAVED_RESPONSE_UNAVAILABLE})
    return benefits


async def reuse_previsit_case(api: ModuleType, *, case: dict, result: dict,
                              inputs: dict, source: dict, session: dict,
                              coverage: dict, provider: dict, background_tasks,
                              requested_stc: list[str], payer_id: str,
                              refresh_benefits: bool, api_key: str | None = None,
                              body: dict | None = None, basic_body: dict | None = None, payer: dict | None = None) -> dict | None:
    """Return an existing or held case result when another request is unsafe."""
    saved = case.get("previsit") or {}
    scheduled = session.get('scheduled_coverage')
    if scheduled and case['id'] == scheduled.get('id') and case.get('revision', 0) != scheduled['revision']:
        raise api.HTTPException(409, 'The saved visit changed before the scheduled payer check.')
    recheck = session.get('date_window_recheck')
    if recheck and (case['id'] != recheck['id'] or str(case.get('revision', 0)) != recheck['revision']
                    or saved.get('request_state') != 'rejected'):
        raise api.HTTPException(409, 'The saved visit changed before the scheduled payer check.')
    if case.get('previsit_discovery', {}).get('request_state') in {'pending', 'indeterminate'}:
        return await api._start_previsit_recovery(case, session, provider, background_tasks)
    if not refresh_benefits and saved.get('request_state') == 'rejected' and saved.get('correction') and case.get('previsit_context'):
        return api._previsit_result(case, session['practice_id'])
    if not refresh_benefits and saved.get('request_state') == 'partial' and case.get('previsit_context'):
        return api._previsit_result(case, session['practice_id'])
    if saved.get('request_state') == 'indeterminate' and case.get('previsit_context'):
        return api._previsit_result(case, session['practice_id'])
    if not refresh_benefits and saved.get('request_state') == 'rejected' and saved.get('identity_retry_version') == 1 and case.get('previsit_context'):
        old = case['previsit_context']['result']
        failure = old.get('eligibility_failure') or {}
        if failure.get('codes'):
            failure = {**api.commercial.eligibility_failure({'errors': [{'code': code} for code in failure['codes']]}), 'attempted_at': failure.get('attempted_at')}
        if {'65', '67', '71', '72', '73', '75'}.intersection(failure.get('codes', [])):
            result.update(eligibility_failure=failure, eligibility_error=old.get('eligibility_error'),
                          issues=[f"{failure['title']}. {failure['action']}"],
                          benefits=api._previsit_benefits({}, coverage, inputs['service_date']))
            await api.run_in_threadpool(api._finish_previsit, result, case, inputs, source, None, session, payer_id)
            result['response_reference'] = old.get('response_reference')
            case = await api.run_in_threadpool(api._save, case, session, 'previsit-rejection-reused')
            return await api._start_previsit_recovery(case, session, provider, background_tasks)
    if not refresh_benefits and saved.get("request_state") == "complete":
        try:
            checked_at = api.datetime.fromisoformat(saved["checked_at"])
            fresh = checked_at + api.timedelta(hours=24) > api.datetime.now(api.timezone.utc)
        except (TypeError, ValueError, KeyError):
            checked_at = None
            fresh = False
        if api.visit_estimate.reconcile_eligibility(source.get('saved_eligibility') or {},
                saved.get('benefits') or {}, saved.get('checked_at'))['requires_review']:
            fresh = False
        # A future-date inquiry may return a snapshot from the day it was sent.
        # Allow one visit-day refresh, including across UTC midnight. A repeated
        # mismatch on that day stays available for review without another POST.
        benefits = saved.get('benefits') or {}
        same_services = saved.get("requested_service_types", [saved.get("requested_service_type", "98")]) == requested_stc
        if checked_at and benefits.get('service_date_matches') is False:
            zone = api.ZoneInfo(api.os.getenv("COMMERCIAL_PRACTICE_TIMEZONE", "America/New_York"))
            today = api.datetime.now(zone).date().isoformat()
            checked = checked_at.astimezone(zone).date().isoformat()
            dates = benefits.get('returned_service_dates') or {}
            if not dates.get('start') or inputs['service_date'] <= today:
                fresh = False
                if (checked == today == inputs['service_date'] and same_services
                        and dates.get('start') and (dates.get('end') or dates['start']) < today
                        and case.get('previsit_context')):
                    return api._previsit_result(case, session['practice_id'])
        change = None
        if fresh and same_services and body and stedi_correction.selected_policy(coverage):
            change = await saved_correction(api, case, body, payer or {'stediId': payer_id}, coverage)
            if change and change.fingerprint != (saved.get('correction') or {}).get('request_sha256'):
                return None
        if fresh and same_services:
            prior = (case.get('previsit_context') or {}).get('result') or {}
            if (prior.get('identity_correction') and saved.get('correction')
                    and prior['identity_correction'].get('request_sha256') == saved['correction'].get('request_sha256')):
                result['identity_correction'] = prior['identity_correction']
            result["checked_at"] = saved.get("checked_at")
            result["benefits"] = dict(saved.get("benefits") or {})
            payload = None
            administrator_state = saved.get('administrator_request_state')
            if case.get("previsit_raw_object_key"):
                try:
                    raw = await api.run_in_threadpool(api.object_store.get_object_bytes, case["previsit_raw_object_key"])
                    payload = api.json.loads(raw)
                except Exception:
                    payload = None
            if (payload and saved.get('correction')
                    and api.hashlib.sha256(raw).hexdigest() != case.get('previsit_raw_sha256')):
                payload = None
            if (payload and api_key and body and basic_body and not administrator_state
                    and not payload.get('_administrator_route') and administrator_route(payload)):
                if change:
                    body, basic_body = corrected_bodies(change)
                linked, administrator_state = await check_administrator(api, primary=payload,
                    coverage=coverage, inputs=inputs, body=body, basic_body=basic_body,
                    api_key=api_key, case=case, session=session)
                if linked:
                    enriched = {**payload, '_service_payloads': {**(payload.get('_service_payloads') or {}), **linked},
                                '_administrator_route': '81040'}
                    enriched_raw = api.json.dumps(enriched).encode()
                    try:
                        new_key = await api.run_in_threadpool(api.object_store.put_staff_document,
                            session['practice_id'], case['id'], 'previsit-stedi-271.json', enriched_raw, 'application/json')
                    except Exception:
                        administrator_state = 'indeterminate'
                        case['previsit']['administrator_request_state'] = 'indeterminate'
                    else:
                        case['previsit_raw_object_key'] = new_key
                        case['previsit_raw_sha256'] = api.hashlib.sha256(enriched_raw).hexdigest()
                        payload = enriched
                if administrator_state in {'partial', 'indeterminate'}:
                    case['previsit']['request_state'] = administrator_state
            if payload is not None:
                result['benefits'] = api._case_benefits(payload, inputs, source, case)
                if administrator_state in {'pending', 'partial', 'indeterminate'}:
                    result['benefits']['requires_review'] = True
                    result['benefits'].setdefault('source_errors', []).append({
                        'path': 'delegated_administrator', 'kind': 'incomplete',
                        'message': 'The delegated office and medical benefit checks are incomplete.'})
                    result['issues'].append('Review the delegated administrator check before collection.')
            if payload is None:
                result['benefits'] = saved_benefits_for_review(result['benefits']) or api._previsit_benefits({}, coverage, inputs['service_date'])
                result['issues'].append(SAVED_RESPONSE_UNAVAILABLE)
            if (payload and case['previsit']['request_state'] == 'complete'
                    and api.hashlib.sha256(raw).hexdigest() == case.get('previsit_raw_sha256')):
                from .commercial_previsit_protection import resolve
                result['eligibility_request_state'] = 'complete'
                result['billing_protection'] = (case.get('previsit_context') or {}).get('result', {}).get('billing_protection')
                await resolve(result, inputs, source, payer_id, payload, session['practice_id'], retained_only=True)
            await api.run_in_threadpool(api._finish_previsit, result, case, inputs, source, payload, session, payer_id)
            if administrator_state is not None:
                case['previsit']['benefits'] = result['benefits']
            if (payload and api_key and administrator_state not in {'pending', 'partial', 'indeterminate'}
                    and (case.get('cpt_authorization') or {}).get('state') not in {'pending', 'indeterminate'}):
                case = await check_cpt_authorization(api, result, case, payload, inputs, session, api_key)
                if (case.get('cpt_authorization') or {}).get('state') == 'complete':
                    await api.run_in_threadpool(api._finish_previsit, result, case, inputs, source, payload, session, payer_id)
            saved_case = await api.run_in_threadpool(api._save, case, session, "previsit-recalculated")
            if api.insurance_identity.unresolved_policy_difference(result['benefits'].get('identity')):
                saved_case.setdefault('previsit_discovery', {'request_state': 'not_requested', 'recovery_requested': True})
                return await api._start_previsit_recovery(saved_case, session, provider, background_tasks)
            if payload and (result['benefits'].get('has_secondary') or
                            (saved_case.get('previsit_discovery') or {}).get('reason_code') == 'multiple_active_policies'):
                await api._check_previsit_cob(saved_case, session, provider)
            return api._previsit_result(saved_case, session['practice_id'])
    if saved.get("request_state") in {"pending", "indeterminate"}:
        result["issues"].append("The payer request is pending or its outcome is unknown. Check Stedi activity before retrying.")
        api.collection_event('eligibility_held', practice_id=session['practice_id'], intake_id=(session.get('intake') or {}).get('id'),
                         case_id=case['id'], stage='eligibility', status=saved.get('request_state'))
        return result
    return None
