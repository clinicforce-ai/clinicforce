"""Resolve service-specific review evidence before pricing a visit."""
from copy import deepcopy
from datetime import date


def review_valid(review: dict, service_date: str, units: int | None) -> bool:
    try:
        return (bool(review.get('reference')) and bool(review.get('verified_at'))
                and date.fromisoformat(review['valid_from']) <= date.fromisoformat(service_date) <= date.fromisoformat(review['valid_to'])
                and units is not None and review.get('units', 0) >= units)
    except (ValueError, KeyError, TypeError):
        return False



def resolve_requirements(benefits: dict, review: dict, service_date: str, units: int | None) -> dict:
    value = deepcopy(benefits)
    requirements = {}
    for kind in ('referral', 'authorization'):
        signal = value.get(kind + '_signal', 'unknown')
        evidence = review.get(kind) or {}
        valid = review_valid(evidence, service_date, units)
        status = evidence.get('status') if valid else 'expired' if evidence else 'not_verified'
        cleared = (signal == 'not_required' and not (valid and status in {'pending', 'denied'})) or (valid and status == 'valid') or (valid and status == 'not_required' and signal != 'required')
        requirements[kind] = {'required': 'not_required' if valid and status == 'not_required' and signal != 'required' else signal, 'payer_signal': signal, 'status': 'not_applicable' if signal == 'not_required' and cleared else status,
                              'reference': evidence.get('reference'), 'verified_at': evidence.get('verified_at'),
                              'verified_by': evidence.get('verified_by'), 'valid_to': evidence.get('valid_to'), 'cleared': cleared}
        if not cleared and signal == 'not_required':
            value.setdefault('review_reasons', []).append(f"Resolve the conflicting {kind} verification before pricing this service.")
        if cleared:
            phrase = 'authorization' if kind == 'authorization' else 'referral'
            value['review_reasons'] = [reason for reason in value.get('review_reasons', [])
                                       if phrase not in reason.lower()]
    value['requirements'] = requirements
    value['requires_review'] = bool(value.get('review_reasons'))
    return value
