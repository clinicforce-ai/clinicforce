"""Practice-scoped CPT recommendation policy. Prices never authorize procedures."""

from __future__ import annotations

import json
import re

from app.insurance import network_participation


class PolicyUnavailable(RuntimeError):
    """An enforced clinic has no readable active policy; do not recommend codes."""


def load(practice_id: str) -> dict | None:
    """Read the current active revision; other clinics retain their existing flow."""
    if not network_participation.is_nmct_practice(practice_id):
        return None
    owner_id = network_participation.NMCT_REGISTERED_PRACTICE_ID
    try:
        from app.core.patient_store import _connection
        with _connection() as connection:
            rows = connection.execute("""SELECT version, config_json FROM practice_cpt_policies
                WHERE practice_id = %s AND status = 'active'""", (owner_id,)).fetchall()
        if len(rows) != 1:
            raise PolicyUnavailable('One active clinic CPT policy is required.')
        config = rows[0]['config_json']
        config = json.loads(config) if isinstance(config, str) else config
        if not isinstance(config, dict) or not isinstance(config.get('historical_frequency'), dict):
            raise PolicyUnavailable('The active clinic CPT policy is invalid.')
        return {'practice_id': owner_id, 'version': rows[0]['version'], **config}
    except PolicyUnavailable:
        raise
    except Exception as exc:
        raise PolicyUnavailable('The active clinic CPT policy could not be loaded.') from exc


def load_for_request(practice_id: str) -> dict | None:
    """Expose a service-unavailable response instead of an unscoped 500."""
    try:
        return load(practice_id)
    except PolicyUnavailable as exc:
        from fastapi import HTTPException
        raise HTTPException(503, str(exc)) from exc


def inventory(policy: dict | None) -> set[str] | None:
    return (set(policy['historical_frequency']) | set(policy.get('approved_prospective_codes', ()))) if policy is not None else None


def allowed(policy: dict | None, code: str, *, automatic: bool = True) -> bool:
    if policy is None:
        return True
    code = str(code or '').upper()
    if code not in inventory(policy) or code in policy.get('blocked_codes', ()):
        return False
    if code in policy.get('manual_review_only', ()):
        return False
    if automatic and code in policy.get('additional_evidence_required', ()):
        return False
    return True


_CODE_IN_TEXT = re.compile(r'(?<![A-Za-z0-9])(?:\d{5}|[A-Za-z]\d{4}|\d{4}[A-Za-z]|NOSHW)(?![A-Za-z0-9])', re.I)


def mentioned_codes(value: object) -> set[str]:
    """Find CPT/HCPCS-looking tokens in a visit reason or model explanation."""
    return {match.group().upper() for match in _CODE_IN_TEXT.finditer(str(value or ''))}


def _mentions_unavailable_code(value: object, policy: dict) -> bool:
    return any(not allowed(policy, code) for code in mentioned_codes(value))


def filter_groups(suggestions: dict, policy: dict | None) -> dict:
    """Filter structured codes and display text without losing code-free questions."""
    if policy is None:
        return suggestions
    groups = []
    for group in suggestions.get('groups') or []:
        if not isinstance(group, dict):
            continue
        codes = []
        for candidate in group.get('codes') or []:
            if not isinstance(candidate, dict) or not allowed(policy, candidate.get('code')):
                continue
            safe = dict(candidate)
            for key in ('description', 'reason', 'unit_label'):
                if _mentions_unavailable_code(safe.get(key), policy):
                    safe[key] = 'Suggested from the documented visit reason; final coding follows care provided.'
            codes.append(safe)
        if codes or not group.get('codes'):
            safe = {**group, 'codes': codes}
            for key in ('label', 'description'):
                if _mentions_unavailable_code(safe.get(key), policy):
                    safe[key] = 'Possible clinic service' if key == 'label' else 'More visit detail is needed to suggest a clinic CPT.'
            groups.append(safe)
    raw_notes = suggestions.get('notes')
    notes = ([note for note in raw_notes if isinstance(note, str)
              and not _mentions_unavailable_code(note, policy)]
             if isinstance(raw_notes, list) else [])
    return {**suggestions, 'groups': groups, 'notes': notes}


def prompt_context(policy: dict | None, *, include_history: bool = False) -> dict:
    if policy is None:
        return {}
    return {'clinic_policy_version': policy['version'],
            'allowed_automatic_codes': sorted(code for code in inventory(policy) if allowed(policy, code)),
            'requires_additional_evidence': sorted(policy.get('additional_evidence_required', ())),
            'manual_review_only': sorted(policy.get('manual_review_only', ())),
            **({'clinic_historical_frequency': policy.get('historical_frequency'),
                'clinic_service_families': policy.get('families'), 'clinic_history_source': policy.get('source')}
               if include_history else {})}
