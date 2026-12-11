"""Refresh stale financial validation on hash-verified saved payer evidence."""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal

from app.core import object_store
from app.insurance.stedi_benefits.fields import _stedi_entries


def refresh_saved_large_limit_errors(result: dict, case: dict) -> None:
    benefits = result.get('benefits') or {}
    errors = benefits.get('source_errors') or []
    if (not any(error.get('kind') == 'invalid_financial_value' for error in errors)
            or (case.get('previsit') or {}).get('request_state') != 'complete'
            or not case.get('previsit_raw_object_key') or not case.get('previsit_raw_sha256')):
        return
    try:
        raw = object_store.get_object_bytes(case['previsit_raw_object_key'])
        if hashlib.sha256(raw).hexdigest() != case['previsit_raw_sha256']:
            return
        rows = {row['evidence_path']: row for row in _stedi_entries(json.loads(raw))}
    except Exception:
        return

    def corrected_large_limit(error: dict) -> bool:
        path = error.get('path') or ''
        row = rows.get(path.removesuffix('.benefitAmount'))
        if (error.get('kind') != 'invalid_financial_value'
                or not path.endswith('.benefitAmount') or not row
                or row.get('code') not in {'F', 'Y'}):
            return False
        try:
            amount = Decimal(str(row.get('benefitAmount')))
            return amount.is_finite() and amount > 1000000
        except Exception:
            return False

    kept = [error for error in errors if not corrected_large_limit(error)]
    if len(kept) == len(errors):
        return
    removed_messages = {error.get('message') for error in errors if corrected_large_limit(error)}
    remaining_messages = {error.get('message') for error in kept}
    stale_messages = removed_messages - remaining_messages
    benefits['source_errors'] = kept
    benefits['review_reasons'] = [reason for reason in benefits.get('review_reasons') or []
                                  if reason not in stale_messages]
    benefits['requires_review'] = bool(benefits['review_reasons'])
    result['issues'] = [issue for issue in result.get('issues') or [] if issue not in stale_messages]
