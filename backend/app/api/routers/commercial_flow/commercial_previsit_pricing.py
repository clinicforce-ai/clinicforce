"""Commercial previsit pricing workflow."""
from __future__ import annotations
from app.api.routers import commercial_estimator as _api
from app.api.routers.commercial_flow.commercial_previsit_catalog import requirement_candidates as _requirement_candidates
from app.api.routers.commercial_flow.commercial_previsit_rate_reference import _attach_temporary_uhc_rates, _attach_temporary_blue_cross_rates, attach_prudent_buyer_office_reference, attach_blue_cross_reference_if_unpriced, prudent_buyer_office_reference
from app.api.routers.commercial_flow.commercial_previsit_network_guard import apply_admin_nonparticipation, apply_nmct_cigna_administrator_attestation, apply_nmct_product_attestation, apply_nmct_library_contract, apply_nmct_contract_absence, scoped_admin_nonparticipation, record_confirmed_out_of_network, resolve_unlinked_blue_route, bluecard_pricing_route
from app.api.routers.commercial_flow.commercial_previsit_service_scope import reviewed_service_types as _reviewed_service_types, office_service_types as _office_service_types
from app.api.routers.commercial_flow.commercial_previsit_context import ecw_case_data as _ecw_case_data
from app.api.routers.commercial_flow.commercial_previsit_context import past_visit_with_saved_estimate as _past_visit_with_saved_estimate
from app.api.routers.commercial_flow.commercial_previsit_context import benefit_context as _benefit_context
from app.api.routers.commercial_flow.commercial_previsit_tpa import merge_administrator_benefits
from app.insurance import aetna_fees, botox_review, cpt_rules, fep_preferred, insurance_product, inventory_certification, library_network_exclusions, group_contract_support, medicare_fees, network_product_roster, payer_fees
from app.insurance.stedi_benefits.payer_order import primary_secondary_order
from app.insurance.stedi_benefits.linked import merge_linked_medical_oop
from app.api.routers.commercial_flow.commercial_previsit_medicare import bind as bind_medicare_part_b, price_original_medicare, apply_part_b_met_deductible
from app.api.routers.commercial_flow import commercial_previsit_epo
def _commercial_slot(appointment_id: str) -> str:
    return "commercial:" + _api.hashlib.sha256(appointment_id.encode()).hexdigest()
def _previsit_service_types(inputs: dict) -> list[str]:
    """Ask for the booked categories, including explicitly combined care."""
    scheduled = [row['code'] for row in inputs.get('lines', []) if row.get('service_status') == 'scheduled' and row.get('code')]
    categories = [_api.visit_estimate.service_type(code, {}) for code in scheduled]
    categories.extend(inputs.get('_selected_service_types') or [])
    if botox_review.is_botox_visit(inputs):
        categories.insert(0, '98')  # BCBSTX returns office-injection terms from this inquiry.
        categories.extend(category for family in ('botulinum_drug', 'chemodenervation')
                          for category in cpt_rules.SERVICE_FAMILIES[family]['eligibility_service_types'])
    if not scheduled:
        reason = str(inputs.get('reason') or '')
        if _api.visit_estimate.is_emg_visit(inputs):
            categories.append('73')
        if _api.visit_estimate.is_spinal_tap(inputs, clinic_abbreviation=inputs.get('spinal_tap_abbreviation') is True):
            categories.append('2')
        if _api.re.search(r'\bskin\s+(?:punch\s+)?(?:bx|biops\w*)\b|\bpunch\s+biops\w*\b', reason, _api.re.I):
            categories.append('2')
        if (not categories and not botox_review.is_botox_visit(inputs)
                or _api.re.search(r'\b(?:f/u|fu|follow[ -]?up)\b', reason, _api.re.I)):
            categories.append('98')
    # Some payers return the office copay only when office care leads a combined inquiry.
    ordered = list(dict.fromkeys(code for code in categories if code))
    if '98' in ordered and '73' in ordered:
        ordered.remove('98')
        ordered.insert(0, '98')
    return list(dict.fromkeys([*ordered, '30']))
def _payer_previsit_service_types(payer_id: str, inputs: dict) -> list[str]:
    requested = _previsit_service_types(inputs)
    # These Aetna routes return remaining office accumulators for STC 98 alone,
    # but can omit them when the same inquiry also asks for general STC 30.
    return ['98'] if payer_id in {'60054', 'HPQRS'} and requested == ['98', '30'] else requested
def _previsit_codes(inputs: dict) -> list[dict[str, _api.Any]]:
    """Office E/M alternatives are coding standards, not a selected service."""
    if botox_review.is_botox_visit(inputs):
        return []  # Booking labels do not select drug, injection or separate E/M.
    scheduled = [row for row in inputs.get("lines", []) if row.get("service_status") == "scheduled" and row.get("code")]
    if scheduled:
        return [{"id": row.get("id") or f"{row['code']}:{index}", "code": row["code"], "source": "eCW scheduled service",
                 "source_detail": row.get("source"), "needs_confirmation": row.get("needs_confirmation", False),
                 "description": row.get("description"), "modifiers": row.get("modifiers") or [], "units": row.get("units")}
                for index, row in enumerate(scheduled)]
    if _api.visit_estimate.is_emg_visit(inputs):
        documented = cpt_rules.documented_ncs_code(str(inputs.get('reason') or ''))
        if documented:
            return [{"id": f"ecw-count:{documented}", "code": documented,
                     "source": "eCW documented study count", "units": 1,
                     "description": f"Nerve conduction, {cpt_rules.NCS_STUDY_RANGES[documented]} studies"}]
        # The booking supports an NCS planning scenario, but says nothing about
        # the number of studies or whether needle muscle work will be done.
        # Price these levels independently; none is a performed or chosen CPT.
        return [{"id": f"ncs-option:{code}", "code": str(code),
                 "source": "conditional NCS alternative", "units": 1,
                 "description": f"Nerve conduction, {cpt_rules.NCS_STUDY_RANGES[str(code)]} studies"}
                for code in range(95907, 95914)]
    # The appointment's explicit new/established label supports a code family;
    # it cannot establish the eventual MDM/time level or that an office visit occurs.
    family = {"new": range(99202, 99206), "established": range(99212, 99216)}.get(inputs.get("visit_type"))
    return [{"id": f"{code}:{index}", "code": str(code), "source": "conditional office E/M alternative", "units": 1}
            for index, code in enumerate(family)] if family else []

def _previsit_range(practice_id: str, inputs: dict, source: dict, payer_id: str,
                    codes: list[dict], benefits: dict, *, payload: dict | None = None,
                    review: dict | None = None, payer_route_id: str | None = None,
                    network_evidence: dict | None = None, payer_name: str = '') -> tuple[dict | None, list[str]]:
    review = review or {}
    if (payload and benefits.get('network_status') == 'out_of_network'
            and any(str(benefits.get(source) or '').startswith('stc30:')
                    for source in ('oop_annual_id', 'oop_id'))):
        merge_linked_medical_oop(payload, benefits, inputs.get('service_date'))
    options = bool(codes) and all(row.get('source') == 'Contract service option' for row in codes) and not review.get('selected_ids')
    alternatives = options or (bool(codes) and all(row.get("source") in {
        "conditional office E/M alternative", "conditional NCS alternative"} for row in codes)
        and not review.get("selected_ids"))
    selected = [row for row in codes if 'selected_ids' not in review or row.get("id") in review['selected_ids']]
    office_types = _api._office_service_types(practice_id, source)
    rates, rules, issues = [], {'office_service_types': office_types, **_api._benefit_context(inputs, source)}, []
    evidence = network_evidence or {}
    if commercial_previsit_epo.current_nmct_scope(practice_id, inputs, source, benefits, evidence, payer_name):
        rules['bcbstx_epo_office'] = True
    fep_name = (benefits.get('plan_details') or {}).get('identified_product')
    fep_product = (fep_name in {'FEP Blue Basic PSHB', 'FEP Blue Standard FEHB'}
                   and source.get('payer_plan_bound') is True
                   and source.get('payer_plan_names') == [fep_name])
    rules['fep_preferred_verified'] = fep_preferred.provider_verified(
        benefits, source, inputs, rules, network_evidence)
    if rules['provider_npi_conflict']:
        issues.append('The eCW rendering NPI conflicts with the selected visit provider; resolve it before pricing.')
    medical_names = (['UnitedHealthcare Choice Plus'] if source.get('_verified_umr_choice_plus')
                     else payer_fees.fee_schedule_products(payer_name, benefits.get('plan_details')))
    product_family = 'original_medicare' if benefits.get('original_medicare') else insurance_product.classify(medical_names, payer_id=payer_id)
    medicare_plan = product_family == 'original_medicare' or product_family.startswith('medicare_advantage_')
    rules.update(original_medicare=product_family == 'original_medicare',
                 cost_share='payer_returned' if product_family == 'original_medicare' else rules.get('cost_share'))
    is_aetna = aetna_fees.is_aetna_payer(payer_name)
    schedule = payer_fees.schedule_for_service(payer_name, medical_names,
                                                str(inputs.get('service_date') or ''))
    schedule_payer = schedule[0] if schedule else None
    rules['aetna_schedule'] = is_aetna
    rules['payer_schedule'] = bool(schedule_payer)
    rules['medicare_advantage'] = product_family.startswith('medicare_advantage_')
    rules['patient_binding'] = (benefits.get('identity') or {}).get('binding') or ''
    rules['product_binding'] = _api.payer_allowance.product_binding(benefits.get('plan_details'))
    if is_aetna:
        rules['cost_share'] = 'payer_returned'
        aetna_category, rates, aetna_issues = aetna_fees.visit_rates(
            payer_name, medical_names, source, benefits, inputs, selected, rules)
        rules['medicare_advantage'] |= aetna_category == 'advantage'
        issues.extend(aetna_issues)
    elif schedule_payer:
        rules['cost_share'] = 'payer_returned'
        rates, schedule_issues = payer_fees.visit_rates(schedule, source, benefits, inputs, selected, rules)
        issues.extend(schedule_issues)
    elif benefits.get('network_status') == 'out_of_network':
        if not medicare_plan and review.get('selected_ids') and _api.network_participation.verified_out_of_network(benefits):
            rates = _api.payer_allowance.quoted_rates(review, selected, payer_id=payer_route_id or payer_id,
                service_date=str(inputs.get('service_date') or ''),
                provider_npi=str(rules.get('provider_npi') or ''),
                place_of_service=str(rules.get('place_of_service') or ''), patient_binding=rules['patient_binding'],
                product_binding=_api.payer_allowance.product_binding(benefits.get('plan_details')))
        if not medicare_plan and len(rates) != len(selected):
            issues.append('Obtain the payer out-of-network allowed amount for each selected CPT; clinic contract and cash prices cannot replace it.')
    elif not medicare_plan:
        try:
            _, network, profile = _api._previsit_practice_path(practice_id, {**inputs, "payer_id": payer_id}, source)
            if network.get("plan_matcher") and not source.get("plan"):
                raise _api.commercial.CommercialError("Clinic pricing: eCW did not return the contract plan identifier.")
            contract = _api._network_contract_evidence(practice_id, network, profile, inputs['service_date'])
            if not contract.get('document_id') and not group_contract_support.pricing_agreement_matches(source.get('_prebooking_contract_evidence'), network, inputs):
                raise _api.commercial.CommercialError(
                    'The Clinical Library has no contract linked to this exact payer product and provider.')
            if (fep_product and 'fep' in str(network.get('network_name') or '').casefold()
                    and 'preferred' in str(network.get('network_name') or '').casefold()
                    and _api.network_participation.verified_in_network(benefits)):
                rules['fep_preferred_verified'] = True
            if not inputs.get("place_of_service"):
                raise _api.commercial.CommercialError("Map the appointment location to its place of service.")
            rates = _api.commercial_store.matching_rates(practice_id, profile, network, inputs["service_date"], selected)
            rules = {**rules, **profile['rules']}
        except (_api.HTTPException, _api.commercial.CommercialError) as exc:
            issues.append(str(exc.detail) if isinstance(exc, _api.HTTPException) else str(exc))
    if medicare_plan and not is_aetna and not schedule_payer:
        rates = []
        for line in selected:
            fee = medicare_fees.estimate_rate(line['code'], line.get('modifiers') or [], line.get('units'),
                service_date=str(inputs.get('service_date') or ''),
                place_of_service=str(rules.get('place_of_service') or ''),
                provider_npi=str(rules.get('provider_npi') or ''),
                patient_binding=rules['patient_binding'])
            if fee:
                rates.append({**fee, 'line_id': line['id'], 'units': line['units'],
                              'product_binding': rules['product_binding']})
        if len(rates) != len(selected):
            issues.append('The approved Medicare fee schedule has no matching unmodified fee for every selected CPT and visit.')
    telehealth_pos_unresolved = _api.visit_estimate.telehealth_pos_unresolved(inputs)
    if _api.visit_estimate.is_telehealth(inputs) and not medicare_plan and not is_aetna and not schedule_payer:
        rates = []
        rules['place_of_service'] = inputs.get('place_of_service')
        issues.append('No telehealth POS 10 or 02 contract rate matched this visit; the clinic office rate is excluded.')
    from .commercial_previsit_rate_fallback import apply_missing_commercial_rates, annotate_missing_rate_prompts
    issues = apply_missing_commercial_rates(selected, rates, rules, issues, benefits, source, inputs, practice_id, payer_name, medicare_plan)
    rules.update(aetna_payer_verified=str(payer_route_id or payer_id).upper() == 'HPQRS', nmct_visit_copay=_api.network_participation.is_nmct_practice(practice_id))
    priced = _api.visit_estimate.price_lines(selected, rates, benefits, rules, payload=payload, service_date=inputs.get('service_date', ''), reviews=review.get('lines'), alternatives=alternatives)
    annotate_missing_rate_prompts(priced, payer_name, medicare_plan)
    if telehealth_pos_unresolved:
        priced['service_issues'] = [*(priced.get('service_issues') or []), 'Confirm the patient telehealth location and obtain benefits for that place of service before collection.']
    if options:
        priced['mode'] = 'options'
        priced['collection'] = {'action': 'choose_services', 'amount_cents': None,
            'reason': 'These are separate one-unit service examples, not a visit total. Choose anticipated services and units to build the visit estimate.'}
    if not selected: issues.append('Confirm the planned services before calculating the visit total.')
    payments = review.get('payments') or {}
    if priced.get('complete') and not priced.get('conditional') and not alternatives and payments.get('reference'):
        amount = max(0, priced['patient_max_cents'] - payments['amount_cents'])
        priced['collection'] = {'action': 'collect_estimate' if amount else 'no_collection', 'amount_cents': amount,
            'reason': 'Estimated responsibility less verified payments received for this visit.',
            'payment_reference': payments['reference'], 'verified_at': payments.get('verified_at')}
    return priced, issues
def _previsit_benefits(payload: dict, coverage: dict, service_date: str | None = None, service_type: str | list[str] = "98",
                       *, inputs: dict | None = None, source: dict | None = None) -> dict:
    context = _api._benefit_context(inputs, source or {}) if inputs else {}
    context.pop('provider_npi_conflict', None)  # Pricing-only guard, not a Stedi normalization field.
    context.pop('provider_office_role', None)  # Published plan pricing only.
    rendering = (source or {}).get('rendering_provider') or {}
    if not rendering.get('first_name') or not rendering.get('last_name'):
        context['provider_npi'] = None  # Do not bind a payer participation statement to an unnamed request provider.
    codes = _api._previsit_codes(inputs) if inputs else []
    office_only = bool(codes) and all(row['code'].isdigit() and
        (99202 <= int(row['code']) <= 99205 or 99212 <= int(row['code']) <= 99215) for row in codes)
    requested = [str(code) for code in service_type] if isinstance(service_type, list) else [str(service_type)]
    summary_service = ('98' if office_only and '98' in requested else
                       next((code for code in requested if code != '30'), requested[0] if requested else '98'))
    delegated = (payload.get('_service_payloads') or {}) if payload.get('_administrator_route') == '81040' else {}
    office_payload = delegated.get('98') if office_only else None
    benefit_payload = office_payload or payload
    benefits = _api.commercial.normalize_stedi_271(benefit_payload, summary_service, False,
        coverage["active_coverages"] > 1 or coverage.get("other_active_coverage", False), service_date=service_date,
        procedure_code=codes[0]['code'] if office_only and len(codes) == 1 else None,
        office_visit=office_only,
        office_service_types=_api._office_service_types('', source or {}), **context)
    benefits['original_medicare'] = _api.stedi_payers.original_medicare_271(benefit_payload)
    if office_only and benefit_payload is payload:
        benefits = merge_linked_medical_oop(payload, benefits, service_date)
    if office_payload:
        merge_administrator_benefits(_api, payload, benefits, delegated, summary_service, service_date, _api._office_service_types('', source or {}), context)
    if diagnostic_payload := (payload.get('_service_payloads') or {}).get('73'):
        benefits['reported_options'].extend({**row, 'id': f"stc73:{row['id']}"} for row in _api.commercial.reported_stedi_options(diagnostic_payload, '73') if row.get('service_type_code') == '73')
    benefits['benefit_source'] = ('Stedi · plan administrator' if office_payload else (payload.get('benefit_source') or 'Stedi') if payload else None)
    if (inputs and source and not coverage.get('other_active_coverage')
            and _api.stedi_discovery.corroborates_patient_policy(payload, inputs, source)
            and _api.stedi_discovery.automatic_match(payload, inputs, source)):
        recorded = _api.insurance_identity.compare(payload, coverage)
        if recorded.get('policy_differences'):
            coverage = _api._discovered_coverage(inputs, source, payload)
            benefits['policy_match'] = {'source': 'payer_response', 'status': 'verified',
                'recorded_differences': recorded['policy_differences']}
            benefits['normalization_notes'].append(
                'The payer linked this patient to the recorded member policy as a dependent. Subscriber details were matched automatically; eCW was not changed.')
    comparison = bind_medicare_part_b(payload, coverage, service_date or '', benefits)
    apply_part_b_met_deductible(benefit_payload, service_date or '', benefits)
    if (payload and source and comparison['status'] != 'review'
            and (order := primary_secondary_order(payload, coverage, source, service_date or ''))):
        benefits['primary_secondary_order'] = order
    if not payload:
        benefits['review_reasons'] = []
        benefits['requires_review'] = False
        return benefits
    if comparison['status'] == 'review':
        benefits['requires_review'] = True
        benefits['review_reasons'].append('The payer response lacks the patient name or member ID needed for this estimate.'
            if comparison.get('reconciliation_rule') == 'stedi_payer_response' else
            'Confirm the member identity: the payer response differs from eCW.'
            if any(row['field'] == 'member_id' for row in comparison['differences']) else
            'Confirm patient identity: the payer and eCW records lack enough matching identifiers.'
            if comparison.get('missing_fields') else
            'The subscriber relationship could not be verified automatically from eCW and payer evidence.'
            if comparison.get('policy_differences') else
            'Confirm patient identity: the payer-returned patient details differ from eCW.')
    return benefits

def _network_contract_evidence(practice_id: str, network: dict, profile: dict, service_date: str = '') -> dict:
    evidence = {key: network.get(key) for key in ('network_name', 'evidence_reference', 'effective_from', 'effective_to')}
    def current(document: dict) -> bool:
        return (document.get('kind') == 'contract' and document.get('content_type') == 'application/pdf'
                and (not service_date or not document.get('effective_from') or document['effective_from'] <= service_date)
                and (not service_date or not document.get('effective_to') or document['effective_to'] >= service_date))
    library_source = (profile.get('rules') or {}).get('library_source') or {}
    document_id = library_source.get('document_id')
    if document_id and network.get('evidence_reference') == library_source.get('reference') == f'library:{document_id}':
        document = _api.staff_store.get_library(document_id, practice_id)
        if (document and current(document)
                and (not service_date or not library_source.get('effective_from')
                     or library_source['effective_from'] <= service_date)
                and document.get('sha256') == library_source.get('sha256')):
            evidence.update(document_id=document_id, document_label=document['label'],
                            locator=library_source.get('locator'),
                            origin=library_source.get('origin'))
    if not evidence.get('document_id') and network.get('payer_connection_id'):
        payer = _api.commercial_store.connection(practice_id, network['payer_connection_id'])
        if payer and payer.get('display_name'):
            contracts = [document for document in _api.staff_store.list_library(practice_id)
                         if current(document)
                         and document.get('payer')
                         and _api.insurance_identity.normalized(document['payer']) == _api.insurance_identity.normalized(payer['display_name'])]
            if len(contracts) == 1:
                evidence.update(related_document_id=contracts[0]['id'], related_document_label=contracts[0]['label'])
            elif len(contracts) > 1:
                evidence['reason'] = 'Multiple current payer contracts are in the Clinical Library; none is linked to this plan.'
    return evidence

def _product_mapping_evidence(profile: dict, network: dict, source: dict, service_date: str) -> dict | None:
    """Retain the administrator record used to alias a payer product."""
    payer_names = source.get('payer_plan_names') or []
    if not payer_names and source.get('payer_plan_bound'):
        payer_names = [source.get('plan')]
    product = _api.insurance_identity.normalized(payer_names[0]) if len(payer_names) == 1 else ''
    if (not source.get('payer_plan_bound') or not product
            or product == _api.insurance_identity.normalized(network.get('plan_matcher'))):
        return None
    row = _api._applicable_product_mapping(network, profile, source, service_date)
    if row and product in {_api.insurance_identity.normalized(name) for name in row.get('products') or []}:
        return {key: row.get(key) for key in ('reference', 'actor_id', 'verified_at',
                                              'valid_from', 'valid_to', 'contract_product',
                                              'rate_plan_matcher', 'network_identifiers')}
    return None

def _apply_inventory_tier(result: dict, benefits: dict, inventory: dict, exclusion: dict) -> None:
    """Use a certified clinic inventory as an operational, never payer-confirmed, tier."""
    if benefits.get('network_conflict'):
        return
    if benefits.get('network_status') == 'in_network' and benefits.get('network_source') in {'payer_participation_message', 'clinic_product_roster'}:
        benefits['network_conflict'] = True
        benefits['network_status'] = 'unknown'
        result['network_evidence'] = {**inventory, 'decision': 'conflicting_network_evidence',
            'reason': 'NMCT’s current product roster or a payer statement conflicts with its certified UHC agreement inventory. Verify the exact product before quoting an in-network amount.'}
        return
    benefits['network_status'] = 'out_of_network'
    benefits['network_source'] = 'clinic_contract_inventory'
    benefits['network_evidence_ids'] = [exclusion['document_id']]
    result['network_evidence'] = {**inventory, 'agreement_exclusion': exclusion,
        'document_id': exclusion['document_id'], 'page': exclusion.get('page'),
        'locator': exclusion.get('locator'),
        'reason': 'NMCT’s certified complete agreement inventory excludes this Regional or Local Medicare Advantage PPO product; out-of-network benefits are used for estimation, without claiming payer confirmation.'}

def _verified_umr_choice_plus(result: dict, benefits: dict, practice_id: str, inputs: dict,
                              source: dict, payload: dict | None) -> bool:
    """Bind a UMR administered Choice Plus card to NMCT's UHC network evidence."""
    card = result.get('card_check') or {}
    scope = source.get('payer_plan_scope') or {}
    identity = benefits.get('identity') or result.get('identity') or {}
    payer_group = str(scope.get('group_number') or '')
    network_names = {network_product_roster.product_key(name)
                     for name in source.get('payer_network_names') or []}
    rendering = str((inputs.get('rendering_provider') or {}).get('npi') or '')
    clinic_rendering = str((source.get('rendering_provider') or {}).get('npi') or '')
    returned = str(((payload or {}).get('provider') or {}).get('npi') or '')
    billing = str((source.get('billing_provider') or {}).get('npi') or '')
    return bool(_api.network_participation.is_nmct_practice(practice_id)
        and str(result.get('payer') or '').strip().casefold() == 'umr'
        and str((payload or {}).get('payerId') or '') == '39026'
        and card.get('status') == 'payer_verified'
        and card.get('umr_choice_plus_candidate') is True
        and card.get('resolved_conflicts') == ['group_number']
        and benefits.get('active') is True and benefits.get('service_date_matches') is not False
        and not benefits.get('has_secondary') and not benefits.get('network_conflict')
        and not benefits.get('source_errors') and not benefits.get('historical_only')
        and not _api.network_participation.verified_out_of_network(benefits)
        and _api.insurance_identity.patient_benefits_bound(identity)
        and source.get('payer_plan_bound') is True
        and network_names == {'unitedhealthcarechoiceplus'}
        and payer_group
        and str(inputs.get('place_of_service') or '') == '11'
        and source.get('location_id') and rendering and rendering == clinic_rendering
        and (not returned or returned in {rendering, billing})
        and _api.commercial_store.matching_network_product(practice_id, 'uhc', 'choiceplus',
                                                            str(inputs.get('service_date') or '')))


def _attach_previsit_pricing(result: dict, practice_id: str, inputs: dict, source: dict,
                             payer_id: str, benefits: dict, *, payload: dict | None = None,
                             review: dict | None = None) -> None:
    # Retain a scoped payer assertion about the requesting provider. A generic
    # in-network benefit schedule alone still cannot establish participation.
    if benefits.get('network_source') != 'payer_participation_message':
        benefits["network_status"] = "unknown"
    nmct = _api.network_participation.is_nmct_practice(practice_id)
    result.pop('temporary_rate_reference', None)
    result.pop('agreement_exclusion', None)
    payer_connections = _api.commercial_store.list_connections(practice_id)
    route_connections = [row for row in payer_connections if row.get('stedi_payer_id') == payer_id]
    connections = [row for row in route_connections if row.get('status') == 'staff_guidance_enabled']
    route_payer = route_connections[0] if len(route_connections) == 1 else None
    service_date, payer_name = str(inputs.get('service_date') or ''), str((route_payer or {}).get('display_name') or result.get('payer') or '')
    umr_choice_plus = _verified_umr_choice_plus(result, benefits, practice_id, inputs, source, payload)
    result['umr_choice_plus_pricing'] = umr_choice_plus
    if umr_choice_plus:
        payer_name = 'UnitedHealthcare'
        source = {**source, '_verified_umr_choice_plus': True,
                  'payer_plan_names': ['Choice Plus']}
    nmct_contract = (_api.network_participation.nmct_library_contract(
        _api.staff_store.list_library(practice_id), payer_name, service_date)
        if nmct and payer_name else None)
    exclusion = library_network_exclusions.applicable_exclusion(
        practice_id, (route_payer or {}).get('display_name') or result.get('payer') or '',
        [*((source.get('payer_plan_names') or []) if source.get('payer_plan_bound') else []),
         source.get('plan') or ''], service_date)
    inventory = (inventory_certification.applicable(practice_id, route_payer, inputs, source, exclusion)
                 if route_payer else None)
    apply_admin_nonparticipation(result, benefits, scoped_admin_nonparticipation(
        practice_id, route_payer, inputs, source,
        source.get('payer_plan_names') or [], str((source.get('payer_plan_scope') or {}).get('group_number') or '')))
    apply_nmct_cigna_administrator_attestation(result, benefits, practice_id, payer_id, payload, inputs, source)
    apply_nmct_product_attestation(result, benefits, practice_id, payer_name, payload, inputs, source, nmct_contract)
    if exclusion:
        result['agreement_exclusion'] = exclusion
        result['network_evidence'] = {**exclusion,
            'reason': 'UHC Regional or Local Medicare Advantage PPO is excluded from the uploaded agreement; check for a separate applicable agreement or product-specific provider participation evidence.'}
    if _api.network_participation.verified_out_of_network(benefits):
        record_confirmed_out_of_network(result, benefits)
    if _api.commercial.is_united_healthcare_payer(
            result, {'displayName': route_payer.get('display_name')} if route_payer else None):
        _attach_temporary_uhc_rates(result, practice_id, inputs, source)
    elif prudent_buyer_office_reference(result):
        attach_prudent_buyer_office_reference(result, practice_id, inputs, source)
    elif (rate_payer_name := str(result.get('payer') or (route_payer or {}).get('display_name') or '')) and benefits.get('original_medicare') is not True and not _api.re.search(
            r'blue cross|bcbstx|blue shield|aetna', rate_payer_name, _api.re.I):
        _attach_temporary_blue_cross_rates(result, practice_id, inputs, source, rate_payer_name)
    if benefits.get('original_medicare') is True: return price_original_medicare(result, practice_id, inputs, source, payer_id, benefits, payload, review, payer_name)
    schedule_products = (['UnitedHealthcare Choice Plus'] if umr_choice_plus else
        (payer_fees.fee_schedule_products(payer_name, benefits.get('plan_details')) or source.get('payer_plan_names')))
    if payer_fees.schedule_for_service(payer_name, schedule_products, service_date):
        if nmct_contract and source.get('payer_plan_bound') is True and not exclusion: apply_nmct_library_contract(result, benefits, nmct_contract)
        for key in ('temporary_rate_reference', 'cigna_clinic_rates', 'cigna_rate_conflict'):
            result.pop(key, None)
        result['price_range'], issues = _api._previsit_range(
            practice_id, inputs, source, payer_id, result['codes'], benefits,
            payload=payload, review=review, payer_route_id=payer_id,
            network_evidence=result.get('network_evidence'), payer_name=payer_name)
        result['issues'].extend(issues)
        return
    if len(connections) != 1:
        apply_nmct_library_contract(result, benefits, nmct_contract)
        if (not exclusion and len(route_connections) <= 1 and resolve_unlinked_blue_route(
                result, practice_id, inputs, source, payer_id, route_payer, benefits)):
            priced_payer_id, priced_source = bluecard_pricing_route(
                source, result.get('network_evidence') or {}, payer_connections, payer_id)
            result['price_range'], issues = _api._previsit_range(
                practice_id, inputs, priced_source, priced_payer_id, result['codes'], benefits,
                payload=payload, review=review, payer_route_id=payer_id,
                network_evidence=result.get('network_evidence'), payer_name=payer_name)
            result['issues'].extend(issues)
            attach_blue_cross_reference_if_unpriced(result, practice_id, inputs, source, payer_name)
            return
        if nmct:
            apply_nmct_contract_absence(result, benefits, payer_name, nmct_contract,
                                        service_date, source.get('payer_plan_bound'))
        if inventory and not nmct_contract:
            _apply_inventory_tier(result, benefits, inventory, exclusion)
        if _api.network_participation.verified_out_of_network(benefits):
            priced_source = {**source, **((result.get('network_evidence') or {}).get('scope') or {})}
            result['price_range'], issues = _api._previsit_range(
                practice_id, inputs, priced_source, payer_id, result['codes'], benefits,
                payload=payload, review=review, payer_route_id=payer_id, payer_name=payer_name)
            result['issues'].extend(issues)
            attach_blue_cross_reference_if_unpriced(result, practice_id, inputs, source, payer_name)
            return
        draft = [row for row in payer_connections if row.get('stedi_payer_id') == payer_id
                 and row.get('status') == 'draft']
        if aetna_fees.is_aetna_payer(payer_name):
            result['price_range'], issues = _api._previsit_range(
                practice_id, inputs, source, payer_id, result['codes'], benefits,
                payload=payload, review=review, payer_route_id=payer_id, payer_name=payer_name)
            result['issues'].extend(issues)
            return
        result["issues"].append(
            "Clinic pricing: this payer's clinic estimator connection is still a draft."
            if not connections and len(draft) == 1 else
            "Clinic pricing: no single approved plan and provider contract is linked to this Stedi payer.")
        result['price_range'] = _api.visit_estimate.price_lines(result['codes'], [], benefits, {'cost_share': 'payer_returned',
            'office_service_types': _api._office_service_types(practice_id, source), 'nmct_visit_copay': nmct,
            **_api._benefit_context(inputs, source)}, payload=payload,
            service_date=inputs.get('service_date', ''), reviews=(review or {}).get('lines'),
            alternatives=not (review or {}).get('selected_ids') and bool(result['codes']) and all(row.get('source') in {
                'conditional office E/M alternative', 'conditional NCS alternative'} for row in result['codes']))
        attach_blue_cross_reference_if_unpriced(result, practice_id, inputs, source, payer_name)
        return
    connection = connections[0]
    scope_complete = all((service_date, (inputs.get('rendering_provider') or {}).get('npi'),
                          (source.get('billing_provider') or {}).get('npi'),
                          source.get('location_id'), inputs.get('place_of_service'), source.get('plan')))
    try:
        if source.get('payer_plan_bound') is False and source.get('payer_plan_names'):
            raise _api.HTTPException(409, 'The payer response has not linked this member product to the visit.')
        if benefits.get('network_status') == 'out_of_network' and not nmct_contract:
            raise _api.HTTPException(422, 'Out-of-network participation is established; in-network contract prices do not apply.')
        _, network, profile = _api._previsit_practice_path(practice_id, {**inputs, "payer_id": connection["id"]}, source)
        evidence = _api._network_contract_evidence(practice_id, network, profile, service_date)
        if exclusion and evidence.get('document_id') == exclusion['document_id']:
            raise _api.HTTPException(409, 'This exact product is excluded from the linked Clinical Library agreement; check a separate applicable agreement.')
        if source.get('pricing_plan_source'):
            evidence['product_source'] = source['pricing_plan_source']
        mapping = _product_mapping_evidence(profile, network, source, service_date)
        if mapping:
            evidence['product_mapping_approval'] = mapping
        if evidence.get('document_id'):
            benefits['network_status'] = 'in_network'
            group_agreement = evidence.get('origin') == 'signed_group_agreement'
            benefits['network_source'] = ('clinic_group_agreement' if group_agreement
                                          else 'clinic_library_contract')
            result['network_evidence'] = {**evidence,
                'decision': 'in_network_contract_supported' if group_agreement else 'confirmed_participating',
                'reason': ('The signed clinic agreement names this network and is linked to the current Library document.'
                           if group_agreement else evidence.get('reason'))}
            if source.get('payer_network_names'):
                evidence['payer_network_name'] = source['payer_network_names'][0]
                evidence['payer_network_source'] = 'Stedi planNetwork'
        elif scope_complete and not exclusion and benefits.get('network_source') != 'clinic_product_roster':
            result['network_evidence'] = {**evidence, 'decision': 'lacking_applicable_network_evidence',
                'reason': evidence.get('reason') or
                'The Clinical Library has no contract linked to this exact payer product and provider.'}
    except _api.HTTPException as exc:
        if str(exc.detail) == 'The clinic fee schedule is not matched to the exact payer product.':
            result['issues'].append(str(exc.detail))
        if scope_complete and str(exc.detail) == 'A sourced nonparticipation rule applies to this provider, product, location and date.':
            benefits['network_status'] = 'out_of_network'
            benefits['network_source'] = 'clinic_nonparticipation_rule'
        if not exclusion and benefits.get('network_source') != 'clinic_product_roster':
            result['network_evidence'] = {'decision': 'out_of_network_confirmed_by_scoped_nonparticipation_record'
                if benefits.get('network_source') == 'clinic_nonparticipation_rule'
                else 'lacking_applicable_network_evidence',
                'reason_code': 'product_link_missing' if str(exc.detail) == 'The clinic fee schedule is not matched to the exact payer product.'
                else 'payer_network_unmatched' if str(exc.detail) == 'The payer-reported member network does not match the clinic contract.'
                else 'contract_scope_unresolved', 'reason': str(exc.detail)}
    if ((result.get('network_evidence') or {}).get('decision') == 'lacking_applicable_network_evidence'
            and not exclusion and not _api.network_participation.verified_out_of_network(benefits)):
        supported = group_contract_support.resolve(practice_id, connection, inputs, source, result, benefits)
        if supported:
            result['network_evidence'] = supported
            benefits['network_status'] = 'in_network'
            benefits['network_source'] = 'clinic_group_agreement'
    if (benefits.get('network_status') == 'unknown' and not nmct and not exclusion
            and source.get('payer_plan_bound') is True and benefits.get('active') is True
            and benefits.get('service_date_matches') is not False
            and group_contract_support.no_blue_contract(practice_id, connection, service_date)):
        benefits['network_status'] = 'out_of_network'
        benefits['network_source'] = 'clinic_no_blue_contract'
    if (inventory and not nmct_contract and benefits.get('network_source') != 'clinic_library_contract'
            and not _api.network_participation.verified_out_of_network(benefits)):
        _apply_inventory_tier(result, benefits, inventory, exclusion)
    apply_nmct_library_contract(result, benefits, nmct_contract)
    if nmct:
        apply_nmct_contract_absence(result, benefits, payer_name, nmct_contract,
                                    service_date, source.get('payer_plan_bound'))
    apply_nmct_cigna_administrator_attestation(result, benefits, practice_id, payer_id, payload, inputs, source)
    apply_nmct_product_attestation(result, benefits, practice_id, payer_name, payload, inputs, source, nmct_contract)
    if _api.network_participation.verified_out_of_network(benefits):
        record_confirmed_out_of_network(result, benefits)
    priced_source = {**source, **((result.get('network_evidence') or {}).get('scope') or {})}
    if benefits.get('network_source') == 'clinic_group_agreement':
        priced_source = group_contract_support.prebooking_pricing_source(priced_source, result.get('network_evidence') or {})
    result["price_range"], issues = _api._previsit_range(practice_id, inputs, priced_source, connection["id"], result["codes"], benefits,
                                                  payload=payload, review=review, payer_route_id=payer_id,
                                                  network_evidence=result.get('network_evidence'), payer_name=payer_name)
    result["issues"].extend(issues)
    attach_blue_cross_reference_if_unpriced(result, practice_id, inputs, source, payer_name)
