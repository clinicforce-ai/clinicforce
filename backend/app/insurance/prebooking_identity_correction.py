"""Use independently bound identity evidence to guide a specific demographic correction."""

from datetime import date
import re

from app.insurance import commercial, identity, prebooking_271, prebooking_identity, prebooking_requirements

def verified_birth_date_transposition(attempts: list[dict], details: dict, payer: dict) -> bool:
    """Corroborate a literal input month/day reversal without disclosing another identity."""
    from app.insurance.prebooking_patient_route import _receipt_candidate

    try:
        entered = date.fromisoformat(details['birth_date'])
        swapped = date(entered.year, entered.day, entered.month).isoformat()
    except (ValueError, TypeError, KeyError):
        return False
    if swapped == entered.isoformat() or details.get('relationship') == 'dependent':
        return False
    identities = set()
    for entry in attempts:
        request, payload = entry['request'], entry['payload']
        original = request.get('subscriber') or {}
        returned = payload.get('subscriber') or {}
        if (not prebooking_requirements.route_contains(payer, request.get('payerId'))
                or not prebooking_requirements.same_payer(payload, payer)
                or commercial.eligibility_errors(payload) or prebooking_271.rejection_rows(payload)
                or not identity.normalized(original.get('memberId')) == identity.normalized(details['member_id'])
                or not (request.get('provider') or {}).get('npi')
                or (request.get('provider') or {}).get('npi') != (payload.get('provider') or {}).get('npi')):
            continue
        if request.get('dependent') or payload.get('dependent') or payload.get('dependents'):
            return False
        birth = identity.birth_date(returned.get('dateOfBirth'))
        if birth != identity.birth_date(original.get('dateOfBirth')):
            continue
        candidate = _receipt_candidate(payload, {**details, 'birth_date': birth})
        if candidate:
            identities.add((birth, prebooking_identity._person_key(candidate.details)))
    return len(identities) == 1 and next(iter(identities))[0] == swapped



def apply_birth_date_confirmation(result: dict, details: dict, payload: dict, *, staff_check: bool) -> None:
    """Ask for a specific corrected input after an exhausted AAA71 rejection."""
    from app.insurance.prebooking_rejections import codes, correctable, error_facts

    if (not staff_check or result['coverage']['status'] != 'payer_rejected' or codes(payload) != {'71'}
            or not correctable(payload) or not all(row['location'] in {'SUBSCRIBER', 'DEPENDENT'} for row in error_facts(payload))):
        return
    transposed = details.get('_prebooking_birth_date_correction') == 'month_day_swap_verified'
    result.update(recovery_reason='birth_date_mismatch', offer_patient_card=False,
                  patient_question='Confirm the patient’s correct date of birth before trying again.')
    result.setdefault('eligibility_recovery', {})['birth_date'] = 'month_day_swap_verified' if transposed else 'confirmation_required'
    result['coverage']['message'] = ('The insurer rejected the entered date of birth. Prior verified evidence corroborates a possible month/day reversal. Confirm the correct date before trying again.'
        if transposed else 'The insurer rejected the entered date of birth. Confirm the patient’s correct birth date before trying again.')


def normalize_member(details: dict) -> dict:
    """Remove the printed issuer marker without changing the rest of the member ID."""
    member = details.get("member_id") or ""
    corrected = re.fullmatch(r"\(80840\)\s*:?\s*([A-Za-z0-9][A-Za-z0-9-]{1,79})", member)
    return {**details, "member_id": corrected[1]} if corrected else details
