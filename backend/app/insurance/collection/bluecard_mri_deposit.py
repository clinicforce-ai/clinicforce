"""Clinic-approved refundable deposit for a scoped BlueCard office plus MRI visit."""

from app.insurance.collection.requirements import requirement_blocker


def apply(result: dict, guidance: dict, review: dict | None, *, safe: bool) -> None:
    policy = result.get('collection_policy') or {}
    proxy = result.get('fee_proxy_estimate') or {}
    price = result.get('price_range') or {}
    if (guidance.get('amount_cents') is not None or not safe
            or proxy.get('basis') != 'bcbstx_bluecard_mri_proxy'
            or proxy.get('status') != 'provisional'
            or policy.get('mode') != 'collect_supported_advance'
            or policy.get('allow_bluecard_mri_refundable_deposit') is not True
            or not policy.get('bluecard_mri_approval_reference')
            or not policy.get('bluecard_mri_approved_at')
            or not all(policy.get(key) for key in ('approved_by', 'approved_at', 'reference'))
            or result.get('payment_mode') == 'cash' or result.get('reference_benefits')
            or result.get('refresh_requires_selection') is True
            or (result.get('recovery') or {}).get('reason_code') == 'multiple_active_policies'
            or price.get('conditional') or price.get('service_issues')
            or requirement_blocker(result) is not None
            or (result.get('encounter_summary') or {}).get('integrity_error')):
        return
    share = proxy.get('patient_share_cents')
    if type(share) is not int or not 0 < share <= 100_000_000:
        return
    payments = (review or {}).get('payments') or {}
    paid = (payments.get('amount_cents') if payments.get('reference') else
            (result.get('arrival_collection') or {}).get('payments_received_cents'))
    if type(paid) is not int or paid < 0:
        paid = 0
    amount = max(0, share - paid)
    guidance.update(
        amount_cents=amount, status='estimated', basis='bcbstx_refundable_advance',
        reference_total_cents=share,
        clinic_fee_reference_cents=proxy['reference_total_cents'],
        reason=('Collect a refundable BlueCard office plus MRI deposit under the clinic-approved '
                'fee-proxy policy. The MRI percentage is assumed from the office benefit and the '
                'published MRI fee is not this member’s confirmed allowance. Apply the deposit '
                'to the processed claim and refund any excess within 30 days.'),
        patient_message=('This is a refundable clinic deposit, not your final insurance share. '
                         'Any excess will be refunded after your claim is processed.'),
        collection_rule={'mode': 'bluecard_mri_refundable_deposit',
                         'reference': policy['bluecard_mri_approval_reference'],
                         'approved_at': policy['bluecard_mri_approved_at']},
    )
    guidance.pop('policy_setup_required', None)
    guidance.pop('positive_advance_policy_missing', None)
