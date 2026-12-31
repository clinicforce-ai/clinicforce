"""Reprice older saved visits whose completed empty eCW read was left in Insurance mode."""
import re
from datetime import date

from app.insurance import amount_explanation, cpt_policy, ecw_billing, network_participation, practice_prices, visit_estimate


def restore_empty_coverage_cash(result: dict, case: dict, practice_id: str | None) -> None:
    source = case['previsit_context'].get('source') or {}
    review = case.get('visit_review') or {}
    if (not practice_id or review.get('payment_mode') is not None
            or result.get('payment_mode') != 'insurance'
            or not ecw_billing.cash_without_coverage(source)
            or result.get('checked_at') or case.get('previsit_discovery')
            or (result.get('benefits') or {}).get('active') is True
            or (result.get('reference_benefits') or {}).get('active') is True):
        return
    result['payment_mode'] = 'cash'
    for key in ('cash_quote', 'cash_schedule', 'practice_cash_source'):
        result.pop(key, None)
    price = result.setdefault('price_range', {})
    price.update(cash_complete=False, cash_min_cents=None, cash_max_cents=None)
    if (price.get('lines') and isinstance(result.get('available_codes'), list)
            and (schedule := practice_prices.current(practice_id, result['service_date']))):
        practice_prices.apply(result, schedule, review)
    practice_prices.apply_visit_quote(result, review)


_ESTABLISHED_EM_CODES = {'99212', '99213', '99214', '99215'}
_TELEHEALTH_BENEFIT_ISSUE = 'Confirm the patient telehealth location and obtain benefits for that place of service before collection.'


def _established_televisit_preview(inputs: dict, source: dict) -> bool:
    """Use completed office-visit history for a provisional consultation price."""
    if (inputs.get('visit_type') == 'new' or inputs.get('lines')
            or not re.fullmatch(r'televisit|telehealth|telemedicine|video visit|virtual visit',
                                str(inputs.get('appointment_type') or '').strip(), re.I)):
        return False
    reason = ' '.join(str(inputs.get('appointment_reason') or '').split()).rstrip('.!')
    if not re.fullmatch(r'(?:televisit|telehealth|telemedicine|video visit|virtual visit|'
                        r'follow[ -]?up(?: visit)?|(?:to )?(?:review(?:ing)?|discuss(?:ing)?) (?:[\w -]+ )?results?|'
                        r'(?:[\w -]+ )?results? (?:review|discussion))', reason, re.I):
        return False
    if inputs.get('visit_type') == 'established':
        return True
    for visit in source.get('recent_completed_appointments') or []:
        if str(visit.get('status') or '').lower() not in {'finished', 'completed'}:
            continue
        try:
            days = (date.fromisoformat(inputs['service_date']) - date.fromisoformat(visit['date'])).days
        except (ValueError, KeyError, TypeError):
            continue
        if 0 < days <= 1095 and (visit.get('visit_type') in {'new', 'established'}
                or set(visit.get('coded_services') or ()) & (_ESTABLISHED_EM_CODES | {'99202', '99203', '99204', '99205'})):
            return True
    return False


def apply_nmct_cash_televisit(result: dict, inputs: dict, source: dict, practice_id: str | None,
                              review: dict, schedule: dict | None = None) -> None:
    """Price one established direct-pay televisit from the clinic cash schedule."""
    explicit_cash = review.get('payment_mode') == 'cash' or source.get('self_pay_recorded')
    empty_coverage = (ecw_billing.cash_without_coverage(source)
                      and (result.get('benefits') or {}).get('active') is not True
                      and (result.get('reference_benefits') or {}).get('active') is not True)
    if (not practice_id or result.get('payment_mode') != 'cash' or not visit_estimate.is_telehealth(inputs)
            or not network_participation.is_nmct_practice(practice_id)
            or not (empty_coverage or explicit_cash)):
        return
    price = result.get('price_range') or {}
    if any(issue != _TELEHEALTH_BENEFIT_ISSUE for issue in price.get('service_issues') or []):
        return
    lines = price.get('lines') or []
    if not lines and not result.get('codes') and not result.get('selected_ids') and 'selected_ids' not in review:
        if not _established_televisit_preview(inputs, source):
            return
        available = result.get('available_codes') or []
        options = [row for row in available if row.get('code') == '99213' and not row.get('modifiers')]
        if len(options) != 1 or not cpt_policy.allowed(cpt_policy.load_for_request(practice_id), '99213'):
            return
        selected = {**options[0], 'units': 1, 'modifiers': [], 'confirmed': False}
        service_id = selected['id']
        result.update(codes=[selected], selected_ids=[service_id], selected_service_count=1,
                      service_selection_status='preview', established_for_planning=True)
        result['service_plan'] = {**visit_estimate.service_plan(available, {**inputs, 'visit_type': 'established'}, source),
            'kind': 'office', 'recommended_ids': [service_id], 'recommended_units': {service_id: 1},
            'selection_source': 'suggested', 'method': 'history',
            'recommendation_basis': 'Provisional established-patient televisit consultation.',
            'assumptions': ['Confirm the planned consultation and documented E/M level before billing.']}
        result['price_range'] = price = visit_estimate.price_lines(
            [selected], [], {}, {}, service_date=inputs['service_date'])
        lines = price['lines']
        result['issues'] = [issue for issue in result.get('issues') or []
                            if issue != 'Confirm the planned services before calculating the visit total.']
    if (price.get('mode') != 'services' or len(lines) != 1 or lines[0].get('code') not in _ESTABLISHED_EM_CODES
            or lines[0].get('units') != 1 or lines[0].get('modifiers')
            or review.get('cash_selection')):
        return
    schedule = schedule or practice_prices.current(practice_id, inputs['service_date'])
    if not schedule:
        price.update(cash_complete=False, cash_min_cents=None, cash_max_cents=None)
        for key in ('cash_quote', 'cash_schedule', 'practice_cash_source'):
            result.pop(key, None)
        return
    # The insured POS/benefit prerequisite does not prevent a direct-pay quote.
    price['service_issues'] = [issue for issue in price.get('service_issues') or []
                               if issue != _TELEHEALTH_BENEFIT_ISSUE]
    practice_prices.apply(result, schedule, review)
    if price['cash_complete'] and not price.get('cash_packages'):
        # The active schedule combines multiple Library files. Identify the row
        # that actually supplied this single consultation's price.
        rule = next((row for row in schedule['rows'] if row['code'] == lines[0]['code'] and not row.get('modifier')), {})
        filename = rule.get('schedule_filename', schedule['filename'])
        effective_from = rule.get('schedule_effective_from', schedule['effective_from'])
        result['cash_quote'].update(source=filename, effective_from=effective_from)
        result['practice_cash_source'].update(filename=filename, effective_from=effective_from,
                                              version=rule.get('schedule_id', schedule['id']))
    practice_prices.apply_visit_quote(result, review)


def apply_unroutable_phcs_cash(result: dict, review: dict | None) -> bool:
    """Show a clinic Cash collection after PHCS payer routing is exhausted."""
    benefits = result.get('benefits') or {}
    recovery = result.get('recovery') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    if (result.get('payment_mode') != 'insurance' or (review or {}).get('payment_mode') is not None
            or not re.match(r'^(?:phcs|multiplan)(?:\s|$)', str(result.get('payer') or ''), re.I)
            or (result.get('eligibility_failure') or {}).get('kind') != 'payer_routing_unresolved'
            or result.get('eligibility_request_state') in {'pending', 'indeterminate'}
            or result.get('checked_at') or benefits.get('active') is not None
            or benefits.get('has_secondary') or benefits.get('coverage_status_conflict')
            or benefits.get('source_errors')
            or recovery.get('state') != 'complete' or recovery.get('exhausted') is not True
            or recovery.get('outcome') not in {'no_match', 'review_needed'}
            or recovery.get('active_policy_count') != 0
            or type(recovery.get('raw_candidate_count')) is not int
            or any(candidate.get('active_medical') is True for candidate in recovery.get('candidates') or [])
            or sum(row.get('status') == 'active' for row in result.get('coverage_records') or []) > 1
            or (result.get('card_check') or {}).get('status') in {'conflict', 'multiple_cards'}
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or len(lines) != 1 or lines[0].get('code') not in {
                '99202', '99203', '99204', '99205', '99212', '99213', '99214', '99215'}
            or lines[0].get('units') != 1
            or not price.get('cash_complete') or price.get('service_issues')
            or type(price.get('cash_min_cents')) is not int
            or not 0 <= price['cash_min_cents'] <= 100_000_000
            or price['cash_min_cents'] != price.get('cash_max_cents')):
        return False
    result['payment_mode'] = 'cash'
    result['cash_fallback'] = {'kind': 'phcs_routing_unresolved', 'reason': (
        'Clinic Cash price for the planned office visit. PHCS/MultiPlan is a network label; the benefit payer '
        'and visit-date coverage remain unverified. Confirm other coverage and the performed CPT before charging.')}
    return True


def finalize_cash_fallback(result: dict, review: dict | None, coverage_conflict: bool) -> None:
    if not coverage_conflict and not result.get('scheduled_coverage'):
        apply_unroutable_phcs_cash(result, review)
    fallback = result.get('cash_fallback')
    if fallback is not None:
        result.pop('emg_option', None)
        fallback.setdefault('reason', 'Clinic self-pay pricing is shown because '
                            + amount_explanation.fallback_cause(result) + '.')
