"""Defer collection when the recorded Medicare identifier cannot be recovered."""
from app.insurance.prebooking_requirements import mbi_format
from app.insurance.stedi_payers import original_medicare_record

REFERENCE = 'Booked Original Medicare identifier recovery hold'
MESSAGE = ('eCW records Medicare Part B. Medicare rejected the member identifier and the automatic '
           'recovery could not verify its replacement. Collect $0 at check-in; eligibility and '
           'any patient balance remain open until the correct policy is verified and the claim is processed.')


def applies(result: dict) -> bool:
    recovery = result.get('recovery') or {}
    failure = result.get('eligibility_failure') or {}
    benefits = result.get('benefits') or {}
    card = result.get('card_check') or {}
    member = (result.get('insurance_details') or {}).get('member_id')
    policies = [row for row in result.get('coverage_records') or [] if row.get('status') == 'active']
    return bool(
        result.get('payment_mode') == 'insurance' and result.get('appointment_id')
        and result.get('ecw_coverage_active') is True
        and original_medicare_record(str(result.get('payer') or ''), str(result.get('plan') or ''))
        and len(policies) == 1 and member and not mbi_format(member)
        and result.get('eligibility_request_state') == 'rejected'
        and failure.get('kind') == 'eligibility_rejected' and failure.get('codes') == ['72']
        and recovery.get('state') == 'complete' and recovery.get('exhausted') is True
        and recovery.get('outcome') == 'no_match' and recovery.get('active_policy_count') == 0
        and recovery.get('raw_candidate_count') == 0
        and benefits.get('active') is None and not benefits.get('has_secondary')
        and not benefits.get('coverage_status_conflict')
        and card.get('status') not in {'conflict', 'mismatch', 'multiple_cards'}
    )


def apply(result: dict, guidance: dict) -> dict:
    if guidance.get('amount_cents') is not None or not applies(result):
        return guidance
    return {**guidance, 'amount_cents': 0, 'status': 'zero_advance',
            'basis': 'claim_after_service',
            'collection_rule': {'mode': 'clinic_zero_arrival_default', 'reference': REFERENCE},
            'reason': MESSAGE,
            'patient_message': 'No payment is requested at check-in. The final balance follows the claim.'}
