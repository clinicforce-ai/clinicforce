"""Commercial previsit finish workflow."""
from __future__ import annotations

from app.api.routers import commercial_estimator as _api
from .commercial_previsit_rate_reference import attach_visit_fee_estimate
from .commercial_previsit_protection import bound_protection
from app.api.routers.commercial_flow.commercial_previsit_catalog import build_catalog
from app.api.routers.commercial_flow.commercial_saved_cash import apply_nmct_cash_televisit
from app.api.routers.commercial_flow.commercial_previsit_requirements import attach_requirements
from app.api.routers.commercial_flow.commercial_previsit_rate_reference import _attach_uhc_dsnp_office_reference
from app.api.routers.commercial_flow.commercial_previsit_network_guard import apply_nmct_aetna_office_attestation
from app.api.routers.commercial_flow.commercial_previsit_tpa import cigna_primary_route
from app.api.routers.commercial_flow.commercial_previsit_card_resolution import confirm_booked_ecw_policy
from app.api.routers.commercial_flow.commercial_recovery_cards import confirm_uhc_medicare_ecw_check
from app.insurance.identity import patient_benefits_bound, patient_plan_applies
from app.insurance import aetna_office_planning, blue_cross_proxy, bluecard_mri_planning, botox_review, choice_plus_emg_proxy, cigna_clinic_quote, cpt_policy, evidence_resolution, payer_fees, published_plan_benefits, uhc_dsnp_office_proxy

def _visit_context_parts(inputs: dict, source: dict) -> dict:
    context = {'coverage': {k: v for k, v in _api._coverage_snapshot(inputs, source).items() if k != 'other_active_coverage'},
               'codes': _api._previsit_codes(inputs),
               'provider': inputs.get('rendering_provider'),
               'provider_evidence': {key: (source.get('rendering_provider') or {}).get(key) for key in ('npi', 'roles')},
               'diagnoses': inputs.get('diagnoses'), 'billing': source.get('billing_provider'),
               'reason': inputs.get('reason'), 'location': source.get('location_id'), 'pos': inputs.get('place_of_service'), 'date': inputs.get('service_date')}
    if inputs.get('telehealth_modality'):
        context['telehealth_modality'] = inputs['telehealth_modality']
    return context


def _four_area_booking(inputs: dict) -> bool:
    reason = str(inputs.get('appointment_reason') or '').strip()
    if not reason:
        context = str(inputs.get('reason') or '').strip()
        labeled = _api.re.search(r'(?:^|;\s*)Reason:\s*([^;]+)', context, _api.re.I)
        reason = labeled.group(1).strip() if labeled else context
    return bool(_api.re.fullmatch(r'EMG\s*4\s*Areas', reason, _api.re.I))


def _visit_context_changes(saved_inputs: dict, saved_source: dict, current_inputs: dict, current_source: dict) -> list[str]:
    saved, current = _visit_context_parts(saved_inputs, saved_source), _visit_context_parts(current_inputs, current_source)
    return [key for key in dict.fromkeys([*saved, *current]) if saved.get(key) != current.get(key)]


def _clinical_context_refreshable(changed: list[str]) -> bool:
    return bool(changed) and set(changed) <= {'codes', 'diagnoses', 'reason'}


def _visit_context_token(inputs: dict, source: dict) -> str:
    context = _visit_context_parts(inputs, source)
    return _api.hashlib.sha256(_api.json.dumps(context, sort_keys=True).encode()).hexdigest()


def _payer_plan_pricing_source(source: dict, payer_plan: dict, benefits: dict,
                               comparison: dict, service_date: str = '') -> dict:
    """Use one matched 271 product when eCW has no product-specific plan label."""
    if (not _api.insurance_identity.generic_plan_label(source.get('plan')) or benefits.get('active') is not True
            or not (patient_plan_applies(benefits, comparison, service_date) if service_date
                    else benefits.get('service_date_matches') is True)
            or not patient_benefits_bound(comparison)):
        return source
    names = {}
    for name in payer_plan.get('names') or []:
        if isinstance(name, str) and name.strip() and not _api.insurance_identity.generic_plan_label(name):
            names.setdefault(_api.insurance_identity.normalized(name), name.strip())
    if len(names) != 1:
        return source
    name = next(iter(names.values()))
    return {**source, 'plan': name, 'pricing_plan_source': 'Stedi eligibility plan name'}


def _stedi_display_policy(result: dict, payload: dict, payer_plan: dict) -> None:
    """Show payer-returned policy values when Stedi supplies the estimate identity."""
    identity = result.get('identity') or (result.get('benefits') or {}).get('identity') or {}
    if identity.get('reconciliation_rule') != 'stedi_payer_response' or not patient_benefits_bound(identity):
        return
    subscriber = _api.commercial.payer_person(payload.get('subscriber') or {})
    details = result.setdefault('insurance_details', {})
    member_source = (details.get('member_source') if details.get('member_source') == 'medicare_mbi_lookup'
                     else 'Stedi eligibility')
    details.update(member_id=subscriber.get('memberId'), member_source=member_source,
                   ecw_member_id=None, group_number=payer_plan.get('group_number'),
                   group_source='Stedi eligibility' if payer_plan.get('group_number') else None,
                   subscriber_first=subscriber.get('firstName'), subscriber_last=subscriber.get('lastName'),
                   subscriber_birth_date=subscriber.get('dateOfBirth'))


def _finish_previsit(result: dict, case: dict, inputs: dict, source: dict, payload: dict | None, session: dict, payer_id: str,
                     *, pricing_source: dict | None = None) -> None:
    token = _api._visit_context_token(inputs, source)
    review = case.get('visit_review') or {}
    if review.get('context_token') != token:
        review = {'context_token': token}
        case['visit_review'] = review
    planning_inputs = {**inputs, 'emg_required': review.get('emg_required'),
                       'separate_em_planned': review.get('separate_em_planned')}
    result['visit_type'] = inputs.get('visit_type')
    if payload:
        confirm_uhc_medicare_ecw_check(result, payload, inputs, source, payer_id)
        confirm_booked_ecw_policy(result, payload, inputs, source, payer_id)
    comparison = result['benefits'].get('identity') or {}
    remembered = ((session.get('intake') or {}).get('patient') or {}).get('insurance_identities') or {}
    evidence = review.get('identity_confirmation') or remembered.get(comparison.get('binding'))
    if (comparison.get('can_confirm') and evidence and evidence.get('binding') == comparison.get('binding')
            and evidence.get('reference') and evidence.get('actor_id') and evidence.get('verified_at')):
        comparison = {**comparison, 'status': 'reconciled', 'evidence': evidence, 'message': ''}
        result['benefits']['review_reasons'] = [r for r in result['benefits'].get('review_reasons', []) if 'identity' not in r]
        result['benefits']['requires_review'] = bool(result['benefits']['review_reasons'])
    result['library_pricing'] = session.get('library_pricing', case.get('library_pricing', []))
    case['library_pricing'] = result['library_pricing']
    result['benefit_source'] = result['benefits'].get('benefit_source') or (payload or {}).get('benefit_source') or ('Stedi' if result.get('checked_at') else None)
    result['payer_source'] = (pricing_source or source).get('payer_source')
    result['identity'] = comparison
    result['benefits']['identity'] = comparison
    result['eligibility_reconciliation'] = _api.visit_estimate.reconcile_eligibility(
        source.get('saved_eligibility') or {}, result['benefits'], result.get('checked_at'))
    if result['eligibility_reconciliation']['requires_review']:
        result['benefits'].setdefault('review_reasons', []).append(result['eligibility_reconciliation']['message'])
        result['benefits']['requires_review'] = True
    administrator = ((payload or {}).get('_service_payloads') or {}) if (payload or {}).get('_administrator_route') == '81040' else {}
    result['nmct_cigna_delegated_office'] = bool(
        _api.network_participation.is_nmct_practice(session['practice_id'])
        and cigna_primary_route(payer_id, payload) and administrator.get('98')
        and str(inputs.get('place_of_service') or '') == '11')
    office_rows = [row for plan in (administrator.get('98') or {}).get('plans') or []
                   for row in (plan.get('benefits') or {}).get('coPayment') or []]
    result['delegated_office_diagnosis_exception_pending'] = bool(not inputs.get('diagnoses')
        and any('Primary diagnosis in range-' in str(note)
                for row in office_rows for note in row.get('messages') or []))
    payer_plan = _api.commercial.plan_details(administrator.get('30') or administrator.get('98') or payload or {})
    payer_plan_bound = patient_plan_applies(result['benefits'], comparison, inputs['service_date'])
    if (payer_plan_bound and payer_plan.get('medicare_hmo_evidence')
            and (result['benefits'].get('plan_details') or {}).get('names') == payer_plan.get('names')):
        result['benefits']['plan_details']['medicare_hmo_evidence'] = payer_plan['medicare_hmo_evidence']
    payer_plan = published_plan_benefits.identify_card_plan(
        payer_plan, result.get('card_check') or {}, str(result.get('payer') or source.get('payer') or ''), payer_plan_bound)
    card_check = result.get('card_check') or {}
    card_reference = published_plan_benefits.conflicting_card_plan_reference(
        payer_plan, card_check, str(result.get('payer') or source.get('payer') or ''),
        result['benefits'], payer_plan_bound, inputs['service_date'])
    if card_reference is not None:
        card_check['published_office_copay_cents'] = card_reference
    if payer_plan.get('cms_plan_id') == 'H7617-057':
        result['benefits']['plan_details'] = payer_plan
    published_plan_benefits.apply_plan_terms(result['benefits'], payer_plan,
                                             inputs['service_date'], payer_plan_bound)
    protection = review.get('billing_protection') or {}
    automatic = result.get('billing_protection') or {}
    if automatic.get('source') in {'CMS HETS', 'Stedi'} and protection.get('status') != 'qmb':
        protection = automatic
    result['billing_protection'] = bound_protection(result, protection, payer_plan, payer_id)
    product_names = ([payer_plan['identified_product']] if payer_plan_bound and payer_plan.get('identified_product')
                     else payer_plan['names'])
    exact_source = {**_payer_plan_pricing_source(pricing_source or source, payer_plan, result['benefits'],
                                                comparison, inputs['service_date']),
                    'payer_plan_names': product_names,
                    'payer_plan_bound': payer_plan_bound,
                    'payer_network_names': payer_plan['network_names'] if payer_plan_bound else [],
                    'payer_verification_party': payer_plan.get('verification_payer') if payer_plan_bound else None,
                    'payer_plan_scope': {key: payer_plan.get(key) for key in ('plan_number', 'group_number')}}
    payer_id, connections, codes, available, uploaded_cash = build_catalog(
        _api, result, session, planning_inputs, source, pricing_source, exact_source, payer_id, payload,
    )
    cpt_policy_revision = result.get('clinic_cpt_policy_version')
    cpt_policy_config = cpt_policy.load_for_request(session['practice_id'])
    if cpt_policy_revision != (cpt_policy_config['version'] if cpt_policy_config else None):
        raise _api.HTTPException(409, 'Clinic CPT policy changed during planning. Retry the visit.')
    # Switching a planned procedure can replace a catalog row's ID while keeping its CPT.
    previous = {row['id']: row for row in result.get('available_codes') or []}
    current = {row['id']: row for row in available}
    for old_id in list(review.get('selected_ids') or []):
        if old_id in current or old_id not in previous:
            continue
        old = previous[old_id]
        matches = [row for row in available if row['code'] == old['code']
                   and (row.get('modifiers') or []) == (old.get('modifiers') or [])]
        if len(matches) != 1:
            continue
        new_id = matches[0]['id']
        review['selected_ids'] = [new_id if key == old_id else key for key in review['selected_ids']]
        for key in ('confirmed_units', 'confirmed_modifiers'):
            if old_id in (review.get(key) or {}):
                review[key][new_id] = review[key].pop(old_id)
        for key in ('lines', 'payer_allowances'):
            (review.get(key) or {}).pop(old_id, None)
    _api.commercial.discard_stale_directory_payer(result, payer_id)
    plan_key = _api.hashlib.sha256(_api.json.dumps([token, review.get('emg_required'), review.get('separate_em_planned'), source.get('recent_completed_appointments', []),
        [(row['id'], row.get('units')) for row in available], cpt_policy_revision], sort_keys=True).encode()).hexdigest()
    prior_plan = case.get('previsit_plan') or {}
    if cpt_policy_config and planning_inputs.get('visit_type') == 'new' and 'selected_ids' not in review:
        plan_key = _api.hashlib.sha256(f'{plan_key}:new-office-default-v2'.encode()).hexdigest()
    if (prior_plan.get('key') != plan_key or prior_plan.get('plan', {}).get('version') != 20
            or botox_review.is_botox_visit(inputs) and prior_plan.get('plan', {}).get('kind') != 'botox'
            or botox_review.is_botox_visit(inputs) and prior_plan.get('plan', {}).get('method') == 'clinician'
            or not prior_plan.get('plan', {}).get('recommended_ids') and _api.cpt_suggester.uncoded_followup_for_planning(planning_inputs, source)
            or prior_plan.get('plan', {}).get('method') == 'unavailable'
            or prior_plan.get('plan', {}).get('llm_replan_required') is True):
        prior_plan = {'key': plan_key, 'plan': _api.cpt_suggester.recommend_visit_plan(
            planning_inputs, source, available, cpt_policy_config)}
        case['previsit_plan'] = prior_plan
    result['service_plan'] = {**prior_plan['plan'], 'selection_source': 'clinician' if 'selected_ids' in review else 'suggested'}
    result['separate_em_planned'] = bool(review.get('separate_em_planned'))
    result['established_for_planning'] = _api.cpt_suggester.established_visit_for_planning(planning_inputs, source)
    auto_units = result['service_plan'].get('recommended_units') or {}
    units = {**auto_units, **(review.get('confirmed_units') or {})}
    result['available_codes'] = [{**row, 'units': units.get(row['id'], row.get('units'))} for row in available]
    if source.get('scheduled_coverage'):
        result['scheduled_coverage'] = True
    result['billing_note'] = _api.ecw_billing.collection_note(source.get('appointment_fields') or [])
    note_self_pay = (result['billing_note'] or {}).get('kind') == 'self_pay'
    route_connections = [row for row in _api.commercial_store.list_connections(session['practice_id'])
                         if row.get('stedi_payer_id') == payer_id]
    route_payer = route_connections[0] if len(route_connections) == 1 else None
    united_healthcare = _api.commercial.is_united_healthcare_payer(
        result, {'displayName': route_payer.get('display_name')} if route_payer else None)
    original_medicare = (result['benefits'].get('original_medicare') is True
        or _api.stedi_payers.original_medicare_route({'stediId': payer_id})
        or _api.stedi_payers.original_medicare_record(str(result.get('payer') or ''), str(source.get('plan') or '')))
    # eCW self-pay fields do not override a recorded Medicare or UHC policy.
    result['payment_mode'] = review.get('payment_mode',
        'insurance' if united_healthcare or original_medicare else
        'cash' if source.get('self_pay_recorded') or note_self_pay or _api.ecw_billing.cash_without_coverage(source) else 'insurance')
    result['ecw_saved_eligibility'] = {k: v for k, v in (source.get('saved_eligibility') or {}).items() if not k.startswith('_')}
    labels = {'refresh_context': 'Visit details', 'selected_ids': 'Services', 'confirmed_units': 'Service quantities', 'payment_mode': 'Payment method',
              'cash_selection': 'Cash package', 'cash_visit_quote': 'Visit cash quote',
              'clear_cash_visit_quote': 'Visit cash quote removed',
              'emg_required': 'EMG testing', 'insurance_check_from': 'Insurance checking date', 'verification': 'Benefit or approval evidence',
              'identity_confirmation': 'Patient identity', 'product_mapping': 'Plan mapping',
              'payer_allowance': 'Payer allowed amount',
              'billing_protection': 'Medicare billing protection',
              'clear_payer_allowance_line_id': 'Payer allowed amount removed',
              'payments_received_cents': 'Recorded payments'}
    labels['botox'] = 'Botox clinical review'
    result['audit_trail'] = [{'checked_at': entry.get('verified_at'), 'by': entry.get('verified_by') or 'Clinic staff',
                            'changes': [label for key, label in labels.items() if key in entry.get('changes', {})]}
                           for entry in case.get('visit_review_history', [])]
    result['referral_evidence'] = source.get('referral_evidence', [])
    result['appointment_context'] = {key: source.get(key) for key in ('location', 'rendering_provider', 'appointment_status')}
    result['appointment_context'].update(appointment_type=inputs.get('appointment_type'), imported_fields=source.get('appointment_fields', []),
                                         place_of_service=inputs.get('place_of_service'),
                                         notes_status=source.get('appointment_notes_status', 'not_exposed'),
                                         timezone=source.get('timezone') or _api.os.getenv('COMMERCIAL_PRACTICE_TIMEZONE', 'America/New_York'))
    result['coverage_records'] = source.get('coverage_records', [])
    result['insurance_fallback'] = {key: value for key, value in source.get('insurance_fallback', {}).items() if key != 'source'}
    by_id = {row['id']: row for row in available}
    selected_ids = [key for key in review.get('selected_ids', result['service_plan']['recommended_ids'])
                    if key in by_id and ('selected_ids' in review or cpt_policy.allowed(cpt_policy_config, by_id[key]['code']))]
    if 'selected_ids' in review or selected_ids:
        codes = [by_id[key] for key in selected_ids]
    result['codes'] = [{**row, 'confirmed': 'selected_ids' in review, 'units': units.get(row['id'], row.get('units')),
                        'modifiers': (review.get('confirmed_modifiers') or {}).get(row['id'], row.get('modifiers') or [])} for row in codes]
    if botox_review.is_botox_visit(inputs) or any(row['code'] in botox_review.SELECTABLE_CODES for row in result['codes']):
        result['botox_review'] = review.get('botox') or {}
    result['service_selection_status'] = 'approved' if 'selected_ids' in review else 'preview'
    result['payer_allowances'] = {key: {field: quote.get(field) for field in
        ('unit_allowed_cents', 'channel', 'reference', 'valid_through', 'verified_at')}
        for key, quote in (review.get('payer_allowances') or {}).items() if isinstance(quote, dict)}
    if selected_ids:
        for row in result['codes']:
            if row.get('source') in {'conditional office E/M alternative', 'Contract service option'}:
                row['source'] = 'Anticipated service from appointment'
    result['patient_details'] = source.get('patient_details', {})
    result['insurance_details'] = {**_api._coverage_snapshot(inputs, source), 'record_status': source.get('coverage_record_status'), 'coverage_period': source.get('coverage_period', {})}
    result['insurance_details']['group_source'] = ('card_ocr' if 'group_number' in (result.get('card_check') or {}).get('fields_added', [])
                                                   else 'eCW Coverage' if result['insurance_details'].get('group_number') else None)
    recovered = case.get('previsit_discovery') or {}
    if recovered.get('outcome') == 'recovered' and recovered.get('identity_binding') == _api._recovery_binding(inputs, source):
        result['insurance_details'].update(recovered.get('verified_coverage') or {})
        result['insurance_details'].update(ecw_member_id=inputs.get('member_id'),
            member_source=recovered.get('evidence_source') or 'Stedi verified coverage',
            group_source=(recovered.get('evidence_source') or 'Stedi verified coverage') if (recovered.get('verified_coverage') or {}).get('group_number') else result['insurance_details'].get('group_source'))
    elif not inputs.get('member_id') and result['benefits'].get('active') is True:
        returned_identity = _api.stedi_discovery.candidate_identity(payload or {}, inputs)
        if returned_identity:
            result['insurance_details'].update(member_id=returned_identity['member_id'], ecw_member_id=None, member_source='Stedi eligibility')
    subscriber = (payload or {}).get('subscriber') or {}
    dependent = (payload or {}).get('dependent') or {}
    result['insurance_details'].update(payer_subscriber=_api.commercial.payer_person(subscriber),
        payer_patient=_api.commercial.payer_person(dependent or subscriber),
        payer_relationship=dependent.get('relationToSubscriber') or ('SELF' if subscriber else None),
        payer_coverage_period=((dependent or subscriber).get('dates') or {}).get('plan') or {})
    result.update(ecw_coverage_active=source.get('active_coverages', 0) > 0, calculated_at=_api._now(), context_token=token, revision=case.get('revision', 0), plan_details={
        'ecw': source.get('plan_details') or {'plan': [source['plan']] if source.get('plan') else []},
        'stedi': payer_plan if payload else {}}, ecw_retrieved_at=source.get('retrieved_at'),
        response_reference=(payload or {}).get('id'), selected_ids=selected_ids or [])
    if payload:
        _stedi_display_policy(result, payload, payer_plan)
    _attach_uhc_dsnp_office_reference(result, inputs)
    cpt_check = case.get('cpt_authorization') or {}
    result['cpt_authorization'] = {key: cpt_check[key] for key in
        ('state', 'service_date', 'pos', 'network', 'patient_binding', 'decisions', 'financial_terms', 'check_id', 'check_ids')
        if key in cpt_check}
    if 'selected_ids' in review or selected_ids:
        result.pop('provisional_scenario', None)
    if 'selected_ids' not in review and not selected_ids and codes and all(row.get('source') in {
            'conditional office E/M alternative', 'conditional NCS alternative'} for row in codes):
        result['provisional_scenario'] = {
            'kind': 'ncs_study_count' if codes[0]['source'] == 'conditional NCS alternative' else 'office_level',
            'count': 1, 'candidate_ids': [row['id'] for row in codes],
            'basis': 'eCW booked EMG/NCS visit' if codes[0]['source'] == 'conditional NCS alternative'
                     else 'eCW booked office visit and patient status'}
    result['selected_service_count'] = len(selected_ids) if selected_ids else (
        (result.get('provisional_scenario') or {}).get('count') or 0)
    result.pop('network_evidence', None)
    result.pop('agreement_exclusion', None)
    result.pop('temporary_rate_reference', None)
    result.pop('pricing_assumptions', None)
    _api._attach_previsit_pricing(result, session['practice_id'], planning_inputs, exact_source, payer_id, result['benefits'], payload=payload,
                            review=review)
    clinical_issues = botox_review.clinical_issues(
        result['codes'], review, botox_visit=botox_review.is_botox_visit(inputs),
        completed=str(source.get('appointment_status') or '').lower() in {'finished', 'completed'},
    )
    if clinical_issues:
        price = result.get('price_range') or {}
        price['service_issues'] = list(dict.fromkeys([*(price.get('service_issues') or []), *clinical_issues]))
        price['complete'] = False
        price['patient_min_cents'] = price['patient_max_cents'] = None
        result['price_range'] = price
        result['issues'].extend(clinical_issues)
    result['arrival_collection'] = _api.visit_estimate.arrival_collection(result.get('price_range') or {}, result['benefits'], review)
    result['planning_estimate'] = (_api.visit_estimate.planning_estimate(result.get('price_range') or {}, result['benefits'], comparison)
                                   if result['arrival_collection']['amount_cents'] is None else None)
    from app.insurance import medicare_biopsy_reference
    result['medicare_biopsy_reference'] = medicare_biopsy_reference.quote(result)
    if len(connections) == 1:
        try:
            _, network, profile = _api._previsit_practice_path(session['practice_id'], {**inputs, 'payer_id': connections[0]['id']},
                                                {**exact_source, 'payer_plan_names': []})
            contract = _api._network_contract_evidence(session['practice_id'], network, profile, inputs['service_date'])
            if (network.get('network_name') and contract.get('document_id')
                    and not (payer_plan.get('identified_product') in {'FEP Blue Basic PSHB', 'FEP Blue Standard FEHB'}
                             and 'fep' not in network['network_name'].casefold())):
                result['mapping_candidate'] = {'network': network['network_name'], 'products': exact_source['payer_plan_names'],
                                               'reference': network['evidence_reference'],
                                               'contract': contract}
            else:
                result.pop('mapping_candidate', None)
        except _api.HTTPException:
            result.pop('mapping_candidate', None)
    if uploaded_cash and not _api.visit_estimate.is_telehealth(planning_inputs):
        cash_review = review
        if (result['payment_mode'] == 'cash'
                and (result.get('price_range') or {}).get('mode') in {'alternatives', 'services'}
                and _four_area_booking(inputs)):
            full_study = _api.practice_prices.unique_named_package(
                uploaded_cash, 'Comprehensive Full Study - Arms & Legs')
            if full_study:
                cash_review = {**review, 'cash_selection': full_study['code'],
                               '_cash_package_scope': 'four_limbs'}
        _api.practice_prices.apply(result, uploaded_cash, cash_review)
    if uploaded_cash and _api.visit_estimate.is_telehealth(planning_inputs):
        apply_nmct_cash_televisit(result, planning_inputs, source, session['practice_id'], review, uploaded_cash)
    _api.practice_prices.apply_visit_quote(result, review)
    attach_requirements(_api, result, case, planning_inputs, source, session, connections, payer_id)
    result.pop('cigna_office_fee_scenarios', None)
    result.pop('fee_proxy_estimate', None)
    if payer_fees.schedule_for_result(result):
        result.pop('temporary_rate_reference', None)
    else:
        if office_scenarios := blue_cross_proxy.cigna_office_fee_scenarios(result, inputs['service_date']):
            result['cigna_office_fee_scenarios'] = office_scenarios
        if proxy := (cigna_clinic_quote.estimate(result, inputs['service_date'])
                     or choice_plus_emg_proxy.choice_plus_emg_estimate(result, inputs['service_date'])
                     or bluecard_mri_planning.estimate(result, inputs['service_date'])
                     or blue_cross_proxy.estimate(result, inputs['service_date'])
                     or uhc_dsnp_office_proxy.estimate(result, inputs['service_date'])
                     or blue_cross_proxy.cigna_estimate(result, inputs['service_date'])
                     or blue_cross_proxy.cigna_oap_family_office_estimate(result, inputs['service_date'])
                     or blue_cross_proxy.cigna_oap_office_scenario(result, inputs['service_date'])):
            result['fee_proxy_estimate'] = proxy
    result.pop('provisional_collection_target', None)
    if not payer_fees.schedule_for_result(result):
        if target := blue_cross_proxy.biopsy_collection_target(result, inputs['service_date']):
            result['provisional_collection_target'] = target
    result['nmct_bcbstx_refundable_advance_enabled'] = _api.network_participation.is_nmct_practice(session['practice_id'])
    result['nmct_fixed_office_copay_advance_enabled'] = result['nmct_bcbstx_refundable_advance_enabled']
    result['ecw_active_coverage_count'] = source.get('active_coverages')
    if (result['benefits'].get('network_status') == 'unknown'):
        apply_nmct_aetna_office_attestation(result, result['benefits'], session['practice_id'],
            inputs, pricing_source or source, (result.get('plan_details') or {}).get('stedi') or {})
    aetna_office_planning.attach(result, inputs)
    attach_visit_fee_estimate(result, session['practice_id'], inputs, source, review)
    result['collection_guidance'] = _api.arrival_zero_default.apply_booked(
        result, _api.collection_guidance.build(result, review), review)
    result.pop('botox_preview', None)
    if botox_review.is_botox_visit(inputs) and payload:
        result['botox_preview'] = botox_review.provisional_office_injection(
            result, _api.commercial.reported_stedi_options(payload, '98'), review)
    result['combined_emg_plan'] = _api.visit_estimate.combined_emg_plan(result, review)
    result.pop('emg_option', None)
    if inputs.get('visit_type') == 'new' and result['payment_mode'] == 'insurance':
        emg_rates, emg_rules = [], {**_api._benefit_context(inputs, source),
            'office_service_types': _api._office_service_types(session['practice_id'], source)}
        if (review.get('emg_required') or any(row['code'] in _api.cpt_rules.NCS_CODES | _api.cpt_rules.EMG_CODES for row in result['codes'])) and len(connections) == 1:
            try:
                _, network, profile = _api._previsit_practice_path(session['practice_id'], {**inputs, 'payer_id': connections[0]['id']}, exact_source)
                emg_rates = _api.commercial_store.matching_rates(session['practice_id'], profile, network, inputs['service_date'], None)
                emg_rules.update(profile['rules'])
            except (_api.HTTPException, _api.commercial.CommercialError):
                pass
        result['emg_option'] = _api.collection_guidance.emg_option(result, emg_rates, emg_rules, payload, inputs['service_date'], review)
    result['encounter_summary'] = _api.encounter_summary.build(result, review)
    result['evidence_resolution'] = evidence_resolution.build(result, source)
    from app.insurance import payer_call_resolution
    payer_call_resolution.attach(result, session['practice_id'])
    guidance = result['collection_guidance']
    emg = result.get('emg_option') or {}
    price = result.get('price_range') or {}
    _api.collection_event('collection_calculated', practice_id=session['practice_id'], intake_id=(session.get('intake') or {}).get('id'),
                     case_id=case.get('id'), stage='calculation',
                     outcome='amount_available' if guidance.get('amount_cents') is not None else 'review_required',
                     status=guidance.get('status'), basis=guidance.get('basis'), payment_mode=result.get('payment_mode'),
                     source='ecw_saved' if str(result.get('benefit_source') or '').lower().startswith('ecw') else
                     'stedi' if result.get('checked_at') else 'none',
                     emg_state='separate' if emg.get('requested') and not emg.get('included') else
                     'included' if emg.get('included') else 'none',
                     amount_cents=guidance.get('amount_cents'), emg_min_cents=emg.get('total_min_cents'),
                     emg_max_cents=emg.get('total_max_cents'), cash_min_cents=price.get('cash_min_cents'),
                     cash_max_cents=price.get('cash_max_cents'), count=len(result.get('codes') or []))
    if result.get('eligibility_timing', {}).get('status') == 'too_early':
        case.setdefault('visit_review', {'context_token': token}).setdefault('insurance_check_from', result['eligibility_timing']['check_from'])
    case['previsit_context'] = {'inputs': inputs, 'source': source, 'payer_id': payer_id,
                              'result': result, 'context_token': token}
