"""Bind a dated payer Part B report to the selected previsit patient."""

from app.insurance import identity
from app.insurance import payer_fees
from app.insurance import medicare_fees
from app.insurance.identity import patient_plan_applies
from app.insurance.stedi_benefits.payer_order import reported_medicare_part_b_secondary, reported_secondary_payer
from app.insurance.stedi_benefits.fields import _stedi_cents, _stedi_entries, eligibility_errors


def restore_saved_cms_ip_rejection(result: dict, case: dict) -> None:
    """Explain an older saved rejection from its checksum-verified Stedi response."""
    failure = result.get('eligibility_failure') or {}
    if ((case.get('previsit') or {}).get('request_state') != 'rejected'
            or failure.get('kind') != 'eligibility_rejected'
            or failure.get('codes') != ['41']
            or not case.get('previsit_raw_object_key') or not case.get('previsit_raw_sha256')):
        return
    from app.api.routers import commercial_estimator as api
    try:
        raw = api.object_store.get_object_bytes(case['previsit_raw_object_key'])
        if api.hashlib.sha256(raw).hexdigest() != case['previsit_raw_sha256']:
            return
        corrected = api.commercial.eligibility_failure(api.json.loads(raw))
    except Exception:
        return
    if corrected.get('kind') == 'cms_us_ip_restriction':
        result['eligibility_failure'] = {**corrected, 'attempted_at': failure.get('attempted_at')}
        result['eligibility_error'] = corrected['kind']


def apply_assumed_met_deductible_plan(result: dict, case: dict) -> None:
    """Show a clinic-assumed Part B scenario without authorizing collection."""
    context = case.get('previsit_context') or {}
    source, inputs = context.get('source') or {}, context.get('inputs') or {}
    if (result.get('planning_estimate') or {}).get('basis') == 'medicare_assumed_met_deductible':
        result.pop('planning_estimate', None)
    benefits = result.get('benefits') or {}
    lines = (result.get('price_range') or {}).get('lines') or []
    policies = sorted((row for row in source.get('coverage_records') or []
                       if row.get('status') == 'active'), key=lambda row: row.get('order') or 999999)
    if (result.get('payment_mode') != 'insurance' or result.get('plan') != 'MB'
            or not str(result.get('payer') or '').casefold().startswith('medicare')
            or result.get('eligibility_request_state') != 'rejected'
            or (result.get('eligibility_failure') or {}).get('kind') != 'cms_us_ip_restriction'
            or (context.get('payer_id') or (result.get('stedi_payer') or {}).get('id')) not in {'CMS', 'JDNSN', 'TPTWE'}
            or benefits.get('active') is not None or result.get('ecw_coverage_active') is not True
            or benefits.get('qmb_status') == 'protected'
            or (result.get('billing_protection') or {}).get('status') == 'qmb'
            or result.get('planning_estimate') or source.get('active_coverages') != 2
            or len(policies) != 2 or [row.get('order') for row in policies] != [1, 2]
            or not source.get('coverage_id')
            or policies[0].get('id') != source.get('coverage_id')
            or not any('medicare' in str(name).casefold() for name in policies[0].get('payer') or [])
            or not any(('blue cross' in str(name).casefold() or 'bcbs' in str(name).casefold())
                       for name in policies[1].get('payer') or [])
            or len(lines) != 1 or lines[0].get('code') != '99203'
            or lines[0].get('units') != 1 or lines[0].get('modifiers')
            or (result.get('price_range') or {}).get('mode') != 'services'
            or result.get('service_date') != inputs.get('service_date')):
        return
    from app.api.routers import commercial_estimator as api
    visit = api._benefit_context(inputs, source)
    if visit.get('provider_npi_conflict'):
        return
    try:
        fee = medicare_fees.estimate_rate('99203', [], 1,
            service_date=result['service_date'],
            place_of_service=str(visit.get('place_of_service') or ''),
            provider_npi=str(visit.get('provider_npi') or ''),
            patient_binding='ecw:' + str(source['coverage_id']))
    except Exception:
        return
    allowed = (fee or {}).get('allowed_cents')
    if type(allowed) is not int or not 0 < allowed <= 100_000_000:
        return
    share = (allowed + 2) // 5
    result['planning_estimate'] = {
        'amount_cents': share, 'min_cents': share, 'max_cents': share,
        'reference_fee_cents': allowed,
        'collectable': False, 'basis': 'medicare_assumed_met_deductible',
        'explanation': ('Clinic planning assumption: the Part B deductible is met and the patient share is '
                        '20% of the dated clinic Medicare CPT 99203 fee. Medicare eligibility, QMB status, '
                        'payer order and Blue Cross payment remain unverified.'),
        'assumptions': ['The Part B deductible is assumed met; no payer balance was returned.',
                        'The CPT and clinic fee are provisional; do not collect this planning share.'],
    }


def apply_part_b_met_deductible(payload: dict, service_date: str, benefits: dict) -> None:
    """Carry a verified zero general Part B remainder into a DBS service scope."""
    if benefits.get('original_medicare') is True:
        # Original Medicare has no annual medical out-of-pocket maximum.
        benefits['review_reasons'] = [reason for reason in benefits.get('review_reasons') or []
            if reason != 'Confirm the remaining individual out-of-pocket maximum.']
        benefits['requires_review'] = bool(benefits['review_reasons'])
    if (benefits.get('original_medicare') is not True or benefits.get('active') is not True
            or benefits.get('service_date_matches') is False
            or benefits.get('deductible_remaining_cents') is not None
            or not identity.patient_benefits_bound(benefits.get('identity'))
            or eligibility_errors(payload) or benefits.get('source_errors')):
        return

    def current(row: dict) -> bool:
        dates = row.get('dates') or {}
        if not isinstance(dates, dict):
            return False
        return all(not isinstance(dates.get(key), dict) or
                   (not dates[key].get('start') or str(dates[key]['start'])[:10] <= service_date)
                   and (not dates[key].get('end') or service_date <= str(dates[key]['end'])[:10])
                   for key in ('eligibility', 'plan', 'benefit'))

    rows = [row for row in _stedi_entries(payload)
            if row.get('code') == 'C'
            and str(row.get('insuranceType') or row.get('insuranceTypeCode') or '').upper() in
                {'MEDICARE_PART_B', 'MB'}
            and '30' in [str(code) for code in row.get('serviceTypeCodes') or []]
            and str(row.get('coverageLevel') or row.get('coverageLevelCode') or '').upper()
                in {'INDIVIDUAL', 'IND'}
            and str(row.get('timeQualifier') or row.get('timeQualifierCode') or '').upper()
                in {'REMAINING', '29'} and current(row)]
    amounts = {_stedi_cents(row.get('benefitAmount')) for row in rows}
    if not rows or amounts != {0}:
        return
    benefits['deductible_remaining_cents'] = 0
    benefits['deductible_id'] = rows[0]['evidence_path']
    benefits['deductible_applicability'] = 'ALREADY_MET'
    missing = 'Confirm the remaining individual deductible that applies to this visit.'
    benefits['review_reasons'] = [reason for reason in benefits.get('review_reasons') or []
                                  if reason != missing]
    benefits['requires_review'] = bool(benefits['review_reasons'])


def bind(payload: dict, coverage: dict, service_date: str, benefits: dict) -> dict:
    reported = reported_medicare_part_b_secondary(payload, service_date) if payload else None
    # This exception binds only the matched dependent; positive collection
    # remains blocked by the separate multi-policy collection gate.
    comparison_coverage = ({**coverage, 'active_coverages': 1}
        if reported and coverage.get('active_coverages', 0) > 1 and coverage.get('coverage_id')
        else coverage)
    comparison = (identity.compare(payload, comparison_coverage)
                  if payload.get('_ecw_response') else
                  identity.stedi_response_identity(payload, comparison_coverage))
    benefits['identity'] = comparison
    if identity.patient_benefits_bound(comparison):
        if named := reported_secondary_payer(payload, service_date):
            benefits['reported_secondary_payer'] = named
        if reported:
            benefits['medicare_part_b_secondary'] = reported
    return comparison


def clear_commercial_network(result: dict, benefits: dict) -> None:
    """A missing commercial contract does not create a Medicare network tier."""
    if benefits.get('network_source') != 'clinic_no_insurer_contract':
        return
    benefits.update(network_status='unknown', network_source=None,
                    network_evidence_ids=[], network_provider_npi=None)
    if (result.get('network_evidence') or {}).get('source') == 'clinic_no_insurer_contract':
        result.pop('network_evidence', None)


def price_original_medicare(result: dict, practice_id: str, inputs: dict, source: dict,
                            payer_id: str, benefits: dict, payload: dict | None,
                            review: dict | None, payer_name: str) -> None:
    from app.api.routers import commercial_estimator as api
    clear_commercial_network(result, benefits)
    result.pop('temporary_rate_reference', None)
    result['price_range'], issues = api._previsit_range(
        practice_id, inputs, source, payer_id, result['codes'], benefits,
        payload=payload, review=review, payer_route_id=payer_id, payer_name=payer_name)
    result['issues'].extend(issues)


def refresh_saved_original_medicare(result: dict, case: dict, practice_id: str,
                                    route_payer: dict | None, reprice) -> bool:
    """Rebuild a saved Medicare projection from intact payer evidence and current fees."""
    if (result.get('benefits') or {}).get('original_medicare') is not True:
        return False
    from app.api.routers import commercial_estimator as api
    context = case.get('previsit_context') or {}
    if (case.get('previsit', {}).get('request_state') != 'complete'
            or not case.get('previsit_raw_object_key') or not case.get('previsit_raw_sha256')):
        result['benefits']['historical_only'] = True
        return True
    try:
        raw = api.object_store.get_object_bytes(case['previsit_raw_object_key'])
        if api.hashlib.sha256(raw).hexdigest() != case['previsit_raw_sha256']:
            raise ValueError('Saved payer checksum mismatch')
        fresh = api._case_benefits(api.json.loads(raw), context.get('inputs') or {},
                                   context.get('source') or {}, case)
        if fresh.get('original_medicare') is not True:
            raise ValueError('Saved payer route changed')
    except Exception:
        result['benefits']['historical_only'] = True
        return True
    result['benefits'] = fresh
    result['identity'] = fresh.get('identity') or result.get('identity')
    reprice(result, case, practice_id, route_payer)
    return True


def restore_saved_humana_hmo_product(result: dict, case: dict) -> None:
    """Recover an older saved Medicare HMO product from its intact payer response."""
    from app.api.routers import commercial_estimator as api
    plan = ((result.get('plan_details') or {}).get('stedi') or {})
    benefits = result.get('benefits') or {}
    service_date = str(((case.get('previsit_context') or {}).get('inputs') or {}).get('service_date') or '')
    if (payer_fees.payer_key(str(result.get('payer') or '')) == 'humana'
            and plan.get('names') and not plan.get('medicare_hmo_evidence')
            and benefits.get('active') is True
            and patient_plan_applies(benefits, result.get('identity') or benefits.get('identity') or {}, service_date)
            and case.get('previsit_raw_object_key') and case.get('previsit_raw_sha256')):
        try:
            raw = api.object_store.get_object_bytes(case['previsit_raw_object_key'])
            if api.hashlib.sha256(raw).hexdigest() == case['previsit_raw_sha256']:
                current = api.commercial.plan_details(api.json.loads(raw))
                if current.get('names') == plan['names'] and current.get('medicare_hmo_evidence'):
                    plan['medicare_hmo_evidence'] = current['medicare_hmo_evidence']
                    if (benefits.get('plan_details') or {}).get('names') == plan['names']:
                        benefits['plan_details']['medicare_hmo_evidence'] = current['medicare_hmo_evidence']
        except Exception:
            pass  # Retain the saved estimate when protected payer evidence is unavailable.

def restore_saved_part_a_office_coverage(result: dict, case: dict) -> None:
    """Remove a legacy office COB flag only when the saved 271 proves it came from Part A."""
    from app.api.routers import commercial_estimator as _api
    context = case.get('previsit_context') or {}
    benefits = result.get('benefits') or {}
    lines = (result.get('price_range') or {}).get('lines') or []
    cob = case.get('previsit_cob') or {}
    # A COB attempt stopped before submission supplies no second-payer evidence.
    cob_has_response = (cob and (cob.get('state') != 'not_ready'
        or cob.get('request_object_key') or cob.get('response_object_key') or cob.get('summary')))
    if (benefits.get('active') is not True or benefits.get('has_secondary') is not True
            or (context.get('source') or {}).get('active_coverages') != 1
            or case.get('previsit_discovery') or cob_has_response
            or (case.get('previsit') or {}).get('request_state') != 'complete'
            or not lines or any(line.get('code') not in {str(n) for n in (*range(99202, 99206), *range(99212, 99216))}
                                for line in lines)
            or not case.get('previsit_raw_object_key') or not case.get('previsit_raw_sha256')):
        return
    try:
        raw = _api.object_store.get_object_bytes(case['previsit_raw_object_key'])
        if _api.hashlib.sha256(raw).hexdigest() != case['previsit_raw_sha256']:
            return
        payload = _api.json.loads(raw)
        rows = [row for row in _stedi_entries(payload) if row.get('code') == 'R']
        if (eligibility_errors(payload) or len(payload.get('plans') or []) != 1
                or not rows or any(row.get('insuranceType') != 'MEDICARE_PART_A' for row in rows)):
            return
    except Exception:
        return
    reason = 'Confirm which plan pays first and how additional coverage applies.'
    for terms in [benefits, *(line.get('benefits') or {} for line in lines)]:
        terms['has_secondary'] = False
        if 'review_reasons' in terms:
            terms['review_reasons'] = [item for item in terms.get('review_reasons') or [] if item != reason]
            terms['requires_review'] = bool(terms['review_reasons'])
