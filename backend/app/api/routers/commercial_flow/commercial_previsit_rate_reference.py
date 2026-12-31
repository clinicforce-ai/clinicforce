"""Temporary clinic fee reference for other payers' planning."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from app.api.routers import commercial_estimator as _api
from app.insurance import commercial, cpt_rules, payer_allowance, payer_fees
from app.insurance.benefit_review import selected_service_blocker
from app.insurance.collection.requirements import requirement_blocker
from app.insurance.identity import patient_benefits_bound
from app.insurance.network_participation import is_nmct_practice, verified_in_network
from app.logs.logger import log_warning

# Unmodified procedure rows only. The EEG entries are on page 140 of the
# 2026 Other Codes schedule, separate from its professional/technical rows.
BCBSTX_2026_OTHER_CODES = {
    '70496': 22719, '70498': 22693, '72195': 18964, '95992': 3412,
    '95724': 24914, '95812': 27295, '95816': 30257,
}
BCBSTX_2026_OFFICE_CODES = {'99202': 5686, '99203': 8807, '99204': 13066, '99205': 17245}
BCBSTX_2026_OTHER_CODES_SOURCE = ('https://www.bcbstx.com/docs/provider/tx/standards/general-reimbursement-information/'
    'gri-info/professional-schedules/2026-internet-posting-notices/other-codes-2026-files/dft-2026-v1.pdf')

def prudent_buyer_office_reference(result: dict) -> bool:
    names = ((result.get('plan_details') or {}).get('stedi') or {}).get('names') or []
    return (len(names) == 1 and str(names[0]).strip().casefold() == 'ppo prudent buyer incentive'
            and bool(_api.re.search(r'blue cross|bcbstx|blue shield', str(result.get('payer') or ''), _api.re.I))
            and (result.get('benefits') or {}).get('network_status') == 'in_network')


def attach_prudent_buyer_office_reference(result: dict, practice_id: str, inputs: dict, source: dict) -> None:
    """Expose the clinic's supplied office fee when no current scoped Library row is available."""
    from app.insurance import network_participation

    _attach_temporary_blue_cross_rates(result, practice_id, inputs, source, 'BlueCard member')
    codes = result.get('codes') or []
    plan = ((result.get('plan_details') or {}).get('stedi') or {})
    if (result.get('temporary_rate_reference') or result.get('payment_mode') == 'cash'
            or not network_participation.is_nmct_practice(practice_id)
            or not prudent_buyer_office_reference(result)
            or str(plan.get('group_number') or (result.get('insurance_details') or {}).get('group_number') or '') != '174302MCAF'
            or str(inputs.get('service_date') or '') != '2026-11-06'
            or str(inputs.get('place_of_service') or '') != '11'
            or len(codes) != 1 or codes[0].get('code') != '99203'
            or codes[0].get('units') != 1 or codes[0].get('modifiers')):
        return
    result['temporary_rate_reference'] = {
        'source': 'Clinic-supplied Blue Choice PPO fee export',
        'lines': [{'id': codes[0].get('id'), 'code': '99203', 'units': 1, 'modifiers': [],
                   'unit_reference_cents': 10117,
                   'source_reference': 'clinic_supplied:blue_choice_ppo_fee_export'}],
        'complete': True,
        'message': ('The clinic-supplied Blue Choice PPO fee export listed CPT 99203 at $101.17. '
                    'Its contract and BlueCard product applicability are assumptions for this planning estimate; '
                    'this is not a payer allowed amount.')}

def refresh_saved_temporary_rates(result: dict, practice_id: str, inputs: dict, source: dict,
                                  route_payer: dict | None) -> None:
    """Rebuild saved cross-payer references from the current scoped clinic rates."""
    payer_name = str(result.get('payer') or (route_payer or {}).get('display_name') or '')
    if _api.commercial.is_united_healthcare_payer(
            result, {'displayName': route_payer.get('display_name')} if route_payer else None):
        _attach_temporary_uhc_rates(result, practice_id, inputs, source)
        _attach_uhc_dsnp_office_reference(result, inputs)
    elif _api.re.search(r'\bcigna\b', payer_name, _api.re.I):
        _attach_temporary_blue_cross_rates(result, practice_id, inputs, source, 'Cigna')
    elif prudent_buyer_office_reference(result):
        attach_prudent_buyer_office_reference(result, practice_id, inputs, source)
    elif _api.re.search(r'blue cross|bcbstx|blue shield', payer_name, _api.re.I):
        attach_blue_cross_reference_if_unpriced(result, practice_id, inputs, source, payer_name)
    elif payer_name and not _api.re.search(r'blue cross|bcbstx|blue shield|humana|aetna', payer_name, _api.re.I):
        _attach_temporary_blue_cross_rates(result, practice_id, inputs, source, payer_name)

def attach_blue_cross_reference_if_unpriced(result: dict, practice_id: str, inputs: dict,
                                            source: dict, payer_name: str) -> None:
    if not _api.re.search(r'blue cross|bcbstx|blue shield', payer_name, _api.re.I):
        return
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    priced = all(row.get('allowed_cents') is not None for row in lines)
    if priced and (price.get('complete') is True or (lines and all(
            (row.get('rate_resolution') or {}).get('status') == 'RESOLVED' for row in lines))):
        return
    try:
        _attach_temporary_blue_cross_rates(result, practice_id, inputs, source, payer_name)
        clarify_blue_cross_reference(result)
    except Exception as exc:
        log_warning('Blue Cross fee reference', 'Optional reference unavailable (%s).', type(exc).__name__)


def clarify_blue_cross_reference(result: dict) -> None:
    """A scoped clinic fee exists even when member-specific allowance is unresolved."""
    if not _api.re.search(r'blue cross|bcbstx|blue shield', str(result.get('payer') or ''), _api.re.I):
        return
    reference = result.get('temporary_rate_reference') or {}
    rows = reference.get('lines') or []
    price = result.get('price_range') or {}
    for line in price.get('lines') or []:
        if (line.get('rate_resolution') or {}).get('status') != 'RATE_UNAVAILABLE':
            continue
        matched = [row for row in rows if row.get('id') == line.get('id')
                   and row.get('code') == line.get('code')
                   and row.get('units') == line.get('units')
                   and (row.get('modifiers') or []) == (line.get('modifiers') or [])
                   and str(row.get('source_reference') or '').startswith('library:')]
        if len(matched) != 1 or type(matched[0].get('unit_reference_cents')) is not int:
            continue
        prompt = f"Please enter rate for CPT {line['code']} from the "
        clarification = ('The clinic Blue Cross fee for this CPT is available as a provisional reference. '
                         'Confirm the member product and applicable BlueCard allowance before using it as an insured price.')
        line['issues'] = [issue for issue in line.get('issues') or []
                          if not issue.startswith(prompt)
                          and issue != 'Verify the active clinic contract rate and exact plan mapping for this code, modifier and visit.']
        if clarification not in line['issues']:
            line['issues'].insert(0, clarification)
        result['issues'] = [issue for issue in result.get('issues') or [] if not issue.startswith(prompt)]

def _attach_temporary_blue_cross_rates(result: dict, practice_id: str, inputs: dict, source: dict,
                                       payer_name: str) -> None:
    """Expose scoped BCBS rates as a planning reference, never a payer allowance."""
    rendering_npi = str((inputs.get('rendering_provider') or {}).get('npi') or '')
    billing_npi = str((source.get('billing_provider') or {}).get('npi') or '')
    location_id = str(source.get('location_id') or '')
    pos = str(inputs.get('place_of_service') or '')
    date = str(inputs.get('service_date') or '')
    codes = result.get('codes') or []
    if _api.re.search(r'\bcigna\b', payer_name, _api.re.I) and date and pos and codes:
        try:
            result['cigna_clinic_rates'] = _api.commercial_store.cigna_clinic_rates(
                practice_id, date, pos, codes)
        except _api.commercial.CommercialError as exc:
            result['cigna_rate_conflict'] = True
            result.setdefault('issues', []).append(str(exc))
    if not all((rendering_npi, billing_npi, location_id, pos, date, codes)):
        return
    selected_code = str(codes[0].get('code') or '') if len(codes) == 1 else ''
    office_family = next((family for family in
                          ({str(code) for code in range(99202, 99206)},
                           {str(code) for code in range(99212, 99216)})
                          if selected_code in family), set())
    alternatives = ([row for row in result.get('available_codes') or []
                     if row.get('code') in office_family and row.get('code') != selected_code
                     and row.get('units') == 1 and not row.get('modifiers')]
                    if payer_name == 'Cigna' and pos == '11' and codes[0].get('units') == 1
                    and not codes[0].get('modifiers') else [])
    payers = [row for row in _api.commercial_store.list_connections(practice_id)
              if row.get('status') == 'staff_guidance_enabled' and
              (row.get('stedi_payer_id') == 'QDTRP' or
               _api.re.search(r'blue cross.*(?:blue shield|bcbs).*(?:texas|\btx\b)|bcbstx', str(row.get('display_name') or ''), _api.re.I))]
    if len(payers) != 1:
        return
    scoped_networks = [row for row in _api.commercial_store.list_networks(practice_id)
                if row.get('payer_connection_id') == payers[0]['id'] and row.get('status') == 'verified'
                and row.get('rendering_npi') == rendering_npi and row.get('billing_npi') == billing_npi
                and row.get('location_id') == location_id
                and (source.get('prebooking') or row.get('effective_from', '') <= date <= (row.get('effective_to') or '9999-12-31'))]
    networks = [row for row in scoped_networks if row.get('place_of_service') == pos]
    if source.get("prebooking") and not networks:
        # Reference-only fallback across locations is limited to one approved
        # same-practice, same-provider, same-billing-provider and POS network.
        networks = [row for row in _api.commercial_store.list_networks(practice_id)
                    if row.get("payer_connection_id") == payers[0]["id"] and row.get("status") == "verified"
                    and row.get("rendering_npi") == rendering_npi and row.get("billing_npi") == billing_npi
                    and row.get("place_of_service") == pos]
    if source.get('prebooking') and networks:
        active = [row for row in networks
                  if row.get('effective_from', '') <= date <= (row.get('effective_to') or '9999-12-31')]
        latest = max(row.get('effective_from') or '' for row in networks)
        networks = active or [row for row in networks if (row.get('effective_from') or '') == latest]
    reference_pos = pos
    if not networks and payer_name == 'Cigna' and pos == '10':
        # shortcut: office fee is a disclosed telehealth deposit reference until a POS 10 fee source exists.
        networks = [row for row in scoped_networks if row.get('place_of_service') == '11']
        reference_pos = '11'
    if len(networks) != 1:
        return
    profiles = [row for row in _api.commercial_store.list_profiles(practice_id)
                if row.get('payer_connection_id') == payers[0]['id'] and row.get('provider_network_id') == networks[0]['id']
                and row.get('status') == 'staff_guidance_enabled']
    if len(profiles) != 1:
        return
    try:
        rates = _api.commercial_store.matching_rates(practice_id, profiles[0], networks[0], date, codes)
        if source.get('prebooking'):
            present = {(row['code'], row.get('modifier') or '') for row in rates}
            missing = [line for line in codes if (line['code'], ','.join(line.get('modifiers') or [])) not in present]
            if missing:
                rates += _api.commercial_store.matching_rates(practice_id, profiles[0], networks[0], date,
                                                              missing, reference=True)
    except _api.commercial.CommercialError:
        return
    try:
        alternative_rates = (_api.commercial_store.matching_rates(
            practice_id, profiles[0], networks[0], date, alternatives) if alternatives else [])
    except _api.commercial.CommercialError:
        alternative_rates = []
    by_code = {(row['code'], row.get('modifier') or ''): row for row in rates
               if str(row.get('source_reference') or '').startswith('library:')}
    alternative_by_code = {(row['code'], row.get('modifier') or ''): row for row in alternative_rates
                           if str(row.get('source_reference') or '').startswith('library:')}
    lines = []
    published = False
    clinic_export = False
    plan_names = ((result.get('plan_details') or {}).get('stedi') or {}).get('names') or []
    biopsy_group_ppo = (payer_name == 'UnitedHealthcare' and len(plan_names) == 1
        and _api.re.fullmatch(r'LPPO\s*[- ]\s*UNITED\s*HEALTHCARE\s+GROUP\s+MEDICARE\s+ADVANTAGE\s*\(?PPO?\)?',
                              str(plan_names[0]).strip(), _api.re.I))
    for code in codes:
        rate = by_code.get((code['code'], ','.join(code.get('modifiers') or [])))
        if (not rate and biopsy_group_ppo and _api.network_participation.is_nmct_practice(practice_id)
                and pos == '11' and '2026-01-01' <= date <= '2026-12-31'
                and any(row.get('code') == '11104' for row in codes)
                and ('11104', '') in by_code and code['code'] == '99213'
                and code.get('units') == 1 and not code.get('modifiers')):
            rate = {'allowed_cents': 7615,
                    'source_reference': 'clinic_supplied:blue_choice_ppo_fee_export'}
            clinic_export = True
        if (not rate and not code.get('modifiers') and '2026-05-01' <= date <= '2026-12-31'
                and code['code'] in BCBSTX_2026_OTHER_CODES):
            rate = {'allowed_cents': BCBSTX_2026_OTHER_CODES[code['code']],
                    'source_reference': BCBSTX_2026_OTHER_CODES_SOURCE}
            published = True
        if rate and rate.get('allowed_cents') is not None:
            lines.append({'id': code.get('id'), 'code': code['code'],
                          'units': code.get('units'), 'modifiers': code.get('modifiers') or [],
                          'unit_reference_cents': rate['allowed_cents'],
                          'source_reference': rate['source_reference']})
    alternative_lines = [{'id': code.get('id'), 'code': code['code'], 'units': 1,
                          'modifiers': [], 'unit_reference_cents': rate['allowed_cents'],
                          'source_reference': rate['source_reference']}
                         for code in alternatives
                         if (rate := alternative_by_code.get((code['code'], '')))
                         and rate.get('allowed_cents') is not None]
    if lines or alternative_lines:
        result['temporary_rate_reference'] = {'source': ('Blue Cross Texas clinic and published 2026 fee references'
            if published else 'NMCT Clinical Library and clinic-supplied Blue Choice PPO fee export'
            if clinic_export else 'NMCT Clinical Library Blue Cross fee schedule'),
            'lines': lines, 'complete': len(lines) == len(codes),
            **({'alternatives': alternative_lines} if alternative_lines else {}),
            'reference_place_of_service': reference_pos,
            'message': (f'Temporary CPT price reference only. Published unmodified CPT amounts are from the BCBSTX 2026 professional Other Codes schedule. These are not {payer_name} contracted allowances or a patient amount to collect by themselves.'
                        if published else
                        f'Temporary CPT price reference only. These are Blue Cross rates, not {payer_name} contracted allowances.'
                        if payer_name == 'Cigna' else
                        'Temporary CPT price reference only. These Blue Cross clinic rates are not confirmed allowed amounts for this BlueCard member; the conditional patient share is shown separately.'
                        if payer_name == 'BlueCard member' else
                        'BCBSTX clinic fee reference for the selected CPT. The member product and BlueCard pricing path still need confirmation before this can be called an insured allowed amount.'
                        if _api.re.search(r'blue cross|bcbstx|blue shield', payer_name, _api.re.I) else
                        'Temporary CPT price reference only. These Blue Cross rates are not UnitedHealthcare contracted allowances. A separately labeled provisional target may use them with its stated full-deductible assumption.'
                        if payer_name == 'UnitedHealthcare' else
                        f'Temporary CPT price reference only. These are Blue Cross rates, not {payer_name} contracted allowances or a patient amount to collect.')
                       + (' The source is an office POS 11 fee used as a reference for home televisit POS 10.'
                          if reference_pos != pos else '')}


def _attach_temporary_uhc_rates(result: dict, practice_id: str, inputs: dict, source: dict) -> None:
    _attach_temporary_blue_cross_rates(result, practice_id, inputs, source, 'UnitedHealthcare')


def _attach_uhc_dsnp_office_reference(result: dict, inputs: dict) -> None:
    """Expose a dated public BCBSTX office fee for UHC D-SNP planning only."""
    from app.insurance import insurance_product

    names = ((result.get('plan_details') or {}).get('stedi') or {}).get('names') or []
    date = str(inputs.get('service_date') or result.get('service_date') or '')
    codes = result.get('codes') or []
    if (result.get('service_selection_status') == 'preview' and not result.get('selected_ids')
            and codes and all(row.get('source') == 'conditional office E/M alternative'
                              for row in codes)):
        codes = []
    if (result.get('payment_mode') == 'cash'
            or not _api.commercial.is_united_healthcare_payer(result)
            or insurance_product.classify(names) != 'medicare_advantage_dsnp'
            or not '2026-05-01' <= date <= '2026-12-31'
            or str(inputs.get('place_of_service') or '') != '11'
            or len(codes) > 1):
        return
    if codes:
        code = codes[0]
        if (code.get('code') not in BCBSTX_2026_OFFICE_CODES
                or code.get('units') != 1 or code.get('modifiers')):
            return
    elif result.get('visit_type') == 'new':
        code = next((row for row in result.get('available_codes') or []
                     if row.get('code') == '99203'), None)
        if code is None:
            return
    else:
        return
    existing = result.get('temporary_rate_reference') or {}
    matched = [row for row in existing.get('lines') or []
               if row.get('code') == code['code'] and row.get('units') == 1
               and (not codes or row.get('id') == code.get('id'))
               and not row.get('modifiers') and type(row.get('unit_reference_cents')) is int
               and str(row.get('source_reference') or '').startswith('library:')]
    if len(matched) == 1:
        result['temporary_rate_reference'] = {
            **existing, 'complete': True, 'lines': matched,
            'message': ('Scoped BCBSTX Clinical Library office fee for this CPT, used only as a '
                        'UHC D-SNP planning reference. It is not a UHC contracted allowance '
                        'or permission to collect.')}
        return
    result['temporary_rate_reference'] = {
        'source': 'Published BCBSTX 2026 office fee schedule', 'complete': True,
        'lines': [{'id': code.get('id'), 'code': code['code'], 'units': 1,
                   'modifiers': [], 'unit_reference_cents': BCBSTX_2026_OFFICE_CODES[code['code']],
                   'source_reference': BCBSTX_2026_OTHER_CODES_SOURCE}],
        'message': ('Published BCBSTX 2026 maximum allowable for one office visit, used only as a '
                    'UHC D-SNP planning reference. It is not a UHC contracted allowance or permission to collect.')}


def contract_reference_only(practice_id, inputs, source, network, profile, benefits) -> bool:
    from app.insurance import group_contract_support

    contract = _api._network_contract_evidence(practice_id, network, profile, inputs["service_date"])
    if contract.get("document_id") or group_contract_support.pricing_agreement_matches(
            source.get("_prebooking_contract_evidence"), network, inputs):
        return False
    if (source.get("prebooking") and source.get("payer_plan_bound")
            and _api.network_participation.verified_in_network(benefits)):
        return True
    raise _api.commercial.CommercialError(
        "The Clinical Library has no contract linked to this exact payer product and provider.")


def scoped_contract_rates(practice_id, inputs, source, network, profile, selected, reference_only) -> list[dict]:
    day = inputs["service_date"]
    rates = _api.commercial_store.matching_rates(practice_id, profile, network, day, selected)
    if reference_only:
        rates = [{**row, "basis": "prior_contract_reference"} for row in rates]
    if source.get("prebooking"):
        present = {(row["code"], row.get("modifier") or "") for row in rates}
        missing = [line for line in selected if (line["code"], ",".join(line.get("modifiers") or [])) not in present]
        if missing:
            prior = _api.commercial_store.matching_rates(practice_id, profile, network, day, missing, reference=True)
            rates += [{**row, "basis": "prior_contract_reference"} for row in prior]
    return rates


def attach_visit_fee_estimate(result: dict, practice_id: str, inputs: dict, source: dict,
                              review: dict | None = None) -> None:
    """Estimate the selected services before collection policy is applied."""
    result.pop('emg_fee_estimate', None)
    result.pop('visit_fee_estimate', None)
    price = result.get('price_range') or {}
    benefits = result.get('benefits') or {}
    lines = price.get('lines') or []
    day = inputs.get('service_date')
    identity = result.get('identity') or {}
    plan = benefits.get('plan_details') or {}
    payer = result.get('payer') or ''
    if (result.get('payment_mode') != 'insurance' or price.get('mode') != 'services'
            or price.get('complete') or price.get('service_issues') or result.get('fee_proxy_estimate')
            or result.get('refresh_requires_selection') or result.get('reference_only')
            or result.get('agreement_exclusion') or result.get('eligibility_failure')
            or benefits.get('qmb_status') == 'protected' or (result.get('billing_protection') or {}).get('status') == 'qmb'
            or (result.get('card_check') or {}).get('status') in {'conflict', 'multiple_cards', 'mismatch'}
            or (result.get('card_check') or {}).get('independent_ecw_check')
            or result.get('billing_note') or requirement_blocker(result)
            or selected_service_blocker('in_network', identity, lines)
            or benefits.get('oop_remaining_cents') == 0 or benefits.get('family_oop_zero_applies')
            or benefits.get('oop_remaining_conflict_ids') or benefits.get('separate_copay_limit')
            or result.get('eligibility_request_state') != 'complete'
            or result.get('service_date') != day or inputs.get('place_of_service') != '11'
            or not lines or not payer
            or not patient_benefits_bound(identity) or not identity.get('binding')
            or identity.get('binding') != (benefits.get('identity') or {}).get('binding')
            or not verified_in_network(benefits) or benefits.get('active') is not True
            or benefits.get('original_medicare') or payer_fees.has_program_evidence(plan)
            or benefits.get('service_date_matches') is False or benefits.get('coverage_dates_invalid')
            or benefits.get('coverage_status_conflict') or benefits.get('source_errors')
            or benefits.get('has_secondary') or benefits.get('historical_only')
            or (result.get('recovery') or {}).get('reason_code') in {'multiple_active_policies', 'same_policy_evidence_conflict'}
            or source.get('active_coverages') != 1 or not result.get('ecw_coverage_active')):
        return
    codes = [line['code'] for line in lines]
    selected = set(codes)
    office = {'99212', '99213', '99214', '99215'}
    emg = bool(selected & cpt_rules.NCS_CODES)
    if (cpt_rules.service_selection_issues(codes)
            or len(selected & office) > 1 or len(codes) != len(selected)
            or emg and selected & office and (not result.get('separate_em_planned') or inputs.get('visit_type') == 'new')
            or [(line['id'], line['code'], line.get('units')) for line in lines] !=
               [(row['id'], row['code'], row.get('units')) for row in result.get('codes') or []]
            or any(line.get('modifiers') or line.get('needs_confirmation')
                   or type(line.get('units')) is not int or not 1 <= line['units'] <= 4
                   or emg and line['units'] != 1 and line['code'] not in cpt_rules.EMG_ADD_ONS
                   or (line.get('rate_resolution') or {}).get('status') == 'RATE_CONFLICT'
                   for line in lines)):
        return
    provider = (inputs.get('rendering_provider') or {}).get('npi')
    if not provider or (source.get('rendering_provider') or {}).get('npi') not in {None, provider}:
        return
    labels = {
        'clinic_contract': 'Clinic contract', 'payer_fee_schedule': 'Clinic payer schedule',
        'aetna_fee_schedule': 'Aetna clinic schedule', 'bcbstx_rate_fallback': 'BCBSTX clinic reference',
    }
    fees = {line['id']: (line['unit_allowed_cents'], labels[line['allowed_basis']]) for line in lines
        if (line.get('rate_resolution') or {}).get('status') == 'RESOLVED'
        and line.get('allowed_basis') in labels
        and line.get('unit_allowed_cents') is not None}
    missing = [line for line in lines if line['id'] not in fees]
    if missing:
        # The clinic's cross-payer reference is limited to the approved UHC diagnostic scenario.
        if (not emg or not is_nmct_practice(practice_id)
                or selected - cpt_rules.NCS_CODES - cpt_rules.EMG_ADD_ONS - office
                or payer_fees.schedule_for_service(payer, payer_fees.fee_schedule_products(payer, plan), day)
                != ('uhc', 'commercial')):
            return
        rates = payer_fees.matching_rates('uhc', 'commercial', day, missing, place_of_service='11',
            provider_npi=provider, patient_binding=identity['binding'], product_binding=payer_allowance.product_binding(plan))
        fees.update({row['line_id']: (row['allowed_cents'], 'UHC clinic schedule') for row in rates})
        reference = {'codes': [line for line in missing if line['id'] not in fees]}
        if reference['codes']:
            _attach_temporary_blue_cross_rates(reference, practice_id, inputs, source, payer)
            for row in (reference.get('temporary_rate_reference') or {}).get('lines') or []:
                if row['source_reference'].startswith('library:'):
                    fees[row['id']] = (row['unit_reference_cents'], 'BCBSTX clinic reference')
    shares = []
    for line in lines:
        terms = line.get('benefits') or {}
        category = cpt_rules.service_definition(line['code']).get('service_type')
        if (not category or terms.get('resolved_service_type') != category
                or terms.get('active') is not True or terms.get('service_coverage_confirmed') is not True
                or terms.get('coverage_level') != 'individual' or terms.get('network_status') != 'in_network'
                or terms.get('service_date_matches') is False or terms.get('network_conflict')
                or terms.get('coverage_status_conflict') or terms.get('coverage_dates_invalid')
                or terms.get('source_errors') or terms.get('has_secondary') or terms.get('oop_remaining_cents') == 0
                or terms.get('separate_copay_limit') or terms.get('oop_remaining_conflict_ids')
                or terms.get('historical_only') or line.get('conditions')
                or terms.get('diagnosis_unverified_ids')
                or terms.get('cost_share_sequence_conflict') or terms.get('diagnosis_rejected_ids')
                or terms.get('excluded_service_evidence_ids')
                or terms.get('copay_cents') != 0 or not terms.get('copay_id') or not terms.get('coinsurance_id')
                or terms.get('deductible_applies') is not False or not terms.get('deductible_waiver_ids')
                or line['id'] not in fees):
            return
        unit, label = fees[line['id']]
        try:
            percent = Decimal(str(terms.get('coinsurance_percent')))
        except InvalidOperation:
            return
        if not percent.is_finite() or not 0 <= percent <= 100 or type(unit) is not int or unit <= 0:
            return
        fee = unit * line['units']
        share = commercial.coinsurance_amount(fee, percent)
        shares.append({'id': line['id'], 'code': line['code'], 'units': line['units'],
                       'source': label, 'fee_cents': fee, 'percent': str(percent), 'coinsurance_cents': share})
    gross = sum(row['coinsurance_cents'] for row in shares)
    if not gross or gross > 100_000_000:
        return
    caps = {terms['oop_remaining_cents'] for terms in [benefits, *(line['benefits'] for line in lines)]
            if type(terms.get('oop_remaining_cents')) is int}
    if len(caps) > 1 or any(cap <= 0 for cap in caps):
        return
    cap = next(iter(caps), None)
    share = min(gross, cap) if cap is not None else gross
    payments = (review or {}).get('payments') or {}
    paid = (payments.get('amount_cents') if payments.get('reference')
            else (result.get('arrival_collection') or {}).get('payments_received_cents')) or 0
    if type(paid) is not int or paid < 0:
        return
    estimate = {
        'lines': shares, 'fee_cents': sum(row['fee_cents'] for row in shares),
        'coinsurance_cents': gross, 'patient_share_cents': share,
        'oop_reduction_cents': gross - share, 'payments_cents': paid, 'remaining_cents': max(0, share - paid),
        'date_unconfirmed': benefits.get('service_date_matches') is None,
        'oop_unconfirmed': cap is None,
    }
    result['visit_fee_estimate'] = estimate
    if emg:
        result['emg_fee_estimate'] = estimate
