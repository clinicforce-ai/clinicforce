"""Read chart-linked claims and distinguish empty results from access failures."""
from types import ModuleType

import httpx

from app.insurance.ecw.ecw_fields import _reference


async def claim_search(backend: ModuleType, source: dict, *, transport=None) -> tuple[str, list[str]]:
    """Keep a denied scope, timeout and empty chart distinct for the recovery agent."""
    if not source.get('_patient_id'):
        return "chart_unavailable", []
    try:
        client_id, issuer = backend.settings()
        async with httpx.AsyncClient(timeout=8, follow_redirects=False, transport=transport) as client:
            token = await backend._access_token(client, client_id, issuer, backend.SCOPES + ('system/Claim.read',))
            rows, timed_out, unavailable = await backend._optional_search(
                client, issuer, token, 'Claim', {'patient': source['_patient_id']}, timeout_seconds=8)
        if timed_out or unavailable:
            return "claim_search_incomplete", []
        ids = list({str(item['value']) for row in rows
                     if _reference(row.get('patient')) == 'Patient/' + source['_patient_id']
                     and row.get('status') not in {'cancelled', 'entered-in-error'}
                     for item in row.get('identifier', []) if item.get('value')})
        return ("claim_identifiers_found" if ids else "no_claim_identifiers"), ids
    except backend.EcwBackendError as exc:
        return ("claim_scope_denied" if exc.reason_code == "oauth_invalid_scope" else "claim_source_unavailable"), []
    except httpx.HTTPError:
        return "claim_source_unavailable", []
