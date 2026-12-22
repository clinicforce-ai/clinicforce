"""Use a scoped BCBSTX clinic fee when a commercial insurer fee is absent."""

from app.logs.logger import log_warning

from .commercial_previsit_rate_reference import _attach_temporary_blue_cross_rates


OON_ALLOWANCE_ISSUE = ('Obtain the payer out-of-network allowed amount for each potentially covered selected CPT; '
                       'clinic contract and cash prices cannot replace it.')


def reconcile_oon_allowance_issue(issues: list[str], selected: list[dict], priced: dict,
                                  benefits: dict, source: dict) -> list[str]:
    """An allowance is immaterial when every planned line has a verified exclusion."""
    from app.insurance import network_participation

    lines = priced.get('lines') or []
    if (OON_ALLOWANCE_ISSUE in issues and source.get('prebooking') is True
            and network_participation.verified_out_of_network(benefits)
            and bool(selected) and len(lines) == len(selected)
            and {line.get('id') for line in lines} == {line.get('id') for line in selected}
            and all(
                (line.get('benefits') or {}).get('service_noncovered_public') is True
                and (line.get('benefits') or {}).get('service_coverage_confirmed') is False
                for line in lines)):
        return [issue for issue in issues if issue != OON_ALLOWANCE_ISSUE]
    return issues


def apply_missing_commercial_rates(selected: list[dict], rates: list[dict], rules: dict,
                                   issues: list[str], benefits: dict, source: dict,
                                   inputs: dict, practice_id: str, payer_name: str,
                                   medicare_plan: bool) -> list[str]:
    from app.insurance import network_participation
    oon_reference = (source.get('prebooking') is True and not benefits.get('original_medicare')
                     and network_participation.verified_out_of_network(benefits))
    if (not selected or medicare_plan and (not source.get('prebooking') or benefits.get('original_medicare'))
            or benefits.get('network_status') != 'in_network' and not oon_reference
            or source.get('payer_plan_bound') is not True or rules['provider_npi_conflict']):
        return issues
    if source.get("prebooking") and not oon_reference:
        from app.insurance.prebooking_reference_pricing import append_estimation_references
        append_estimation_references(selected, rates, practice_id, inputs.get("service_date", ""),
            inputs.get("place_of_service"), source=source, inputs=inputs,
            product=source.get("_prebooking_rate_product") or benefits.get("plan_details") or {}, scoped_only=True,
            payer_name=payer_name)
    missing = [line for line in selected if not any(
        rate.get('code') == line.get('code')
        and (rate.get('modifier') or '') == ','.join(line.get('modifiers') or [])
        and (not rate.get('line_id') or rate['line_id'] == line.get('id'))
        for rate in rates)]
    if not missing:
        return issues
    if oon_reference:
        rules['allow_out_of_network_reference'] = True
    reference = {'codes': missing, 'plan_details': {'stedi': benefits.get('plan_details') or {}}}
    try:
        _attach_temporary_blue_cross_rates(reference, practice_id, inputs, source, payer_name)
    except Exception as exc:
        log_warning('BCBSTX fee fallback', 'Scoped fee lookup unavailable (%s).', type(exc).__name__)
    fee_reference = reference.get('temporary_rate_reference') or {}
    if str(fee_reference.get('reference_place_of_service') or inputs.get('place_of_service') or '') != str(inputs.get('place_of_service') or ''):
        fee_reference = {}
    for row in fee_reference.get('lines') or []:
        basis = 'bcbstx_rate_fallback' if str(row.get('source_reference') or '').startswith('library:') else None
        if source.get('prebooking'):
            from app.insurance.prebooking_reference_pricing import blue_cross_reference_basis
            basis = blue_cross_reference_basis(row, inputs.get('place_of_service') or '', inputs.get('service_date') or '')
        if not basis:
            continue
        rates.append({'id': f"bcbstx-fallback:{row['id']}", 'line_id': row['id'],
                      'code': row['code'], 'modifier': ','.join(row.get('modifiers') or []),
                      'units': row['units'], 'allowed_cents': row['unit_reference_cents'],
                      'basis': basis, 'source_reference': row['source_reference']})
    if any(rate.get('basis') in {'bcbstx_rate_fallback', 'bcbstx_published_reference'} for rate in rates):
        rules['cost_share'] = rules.get('cost_share') or 'payer_returned'
    if source.get("prebooking"):
        from app.insurance.prebooking_reference_pricing import append_estimation_references
        append_estimation_references(selected, rates, practice_id, inputs.get("service_date", ""),
                                     inputs.get("place_of_service"), source=source, inputs=inputs,
                                     product=(source.get("_prebooking_rate_product") or benefits.get("plan_details") or {}) if not oon_reference else {})
    unresolved = [line for line in missing if not any(
        rate.get('line_id') == line.get('id') and rate.get('basis') in {
            'bcbstx_rate_fallback', 'bcbstx_published_reference', 'medicare_fee_benchmark', 'clinic_cash_schedule_reference', 'tic_published_reference', 'historical_adjudicated_reference'}
        for rate in rates)]
    if not unresolved:
        issues = [issue for issue in issues if 'fee schedule has no' not in issue.lower()]
    for line in unresolved:
        issues.append(f"Please enter rate for CPT {line['code']} from the {payer_name} fee schedule.")
    return issues


def annotate_missing_rate_prompts(priced: dict, payer_name: str, medicare_plan: bool) -> None:
    if medicare_plan:
        return
    for line in priced.get('lines') or []:
        if (line.get('rate_resolution') or {}).get('status') == 'RATE_UNAVAILABLE':
            prompt = f"Please enter rate for CPT {line['code']} from the {payer_name} fee schedule."
            if prompt not in line['issues']:
                line['issues'].insert(0, prompt)
