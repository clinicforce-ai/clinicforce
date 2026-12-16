"""Practice-scoped CPT recommendation policy. Prices never authorize procedures."""

from __future__ import annotations

import json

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
    return set(policy['historical_frequency']) if policy is not None else None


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


def filter_groups(suggestions: dict, policy: dict | None) -> dict:
    """Filter model and history fallback output without losing code-free questions."""
    if policy is None:
        return suggestions
    groups = []
    for group in suggestions.get('groups') or []:
        if not isinstance(group, dict):
            continue
        codes = [candidate for candidate in group.get('codes') or []
                 if isinstance(candidate, dict) and allowed(policy, candidate.get('code'))]
        if codes or not group.get('codes'):
            groups.append({**group, 'codes': codes})
    return {**suggestions, 'groups': groups}


def prompt_context(policy: dict | None) -> dict:
    if policy is None:
        return {}
    return {'clinic_policy_version': policy['version'],
            'allowed_automatic_codes': sorted(code for code in inventory(policy) if allowed(policy, code)),
            'requires_additional_evidence': sorted(policy.get('additional_evidence_required', ())),
            'manual_review_only': sorted(policy.get('manual_review_only', ()))}
