"""Patient-specific eCW recovery using only the existing practice credential."""

from __future__ import annotations

import asyncio
import re

import httpx
from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.core import prebooking_identity_store as store
from app.insurance import ecw_backend, prebooking_ecw_index, prebooking_identity

MAX_CHARTS = 4
_CHART_ID = re.compile(r"[A-Za-z0-9.\-]{1,200}")


async def _demographic_search(client, issuer, token, details):
    """Search by exact typed identifier and DOB, then test a DOB filter if needed."""
    dob = details["birth_date"]
    completed_search = False
    for params in ({"identifier": details["member_id"], "birthdate": dob}, {"birthdate": dob}):
        try:
            rows = await ecw_backend._search(client, issuer, token, "Patient", params, max_rows=MAX_CHARTS + 1)
        except ecw_backend.EcwBackendError as exc:
            cause = exc.__cause__
            if isinstance(cause, httpx.HTTPStatusError) and cause.response.status_code in {400, 422}:
                continue
            raise
        completed_search = True
        if len(rows) > MAX_CHARTS:
            return [], "ecw_demographic_search_limited"
        charts = [row["id"] for row in rows if row.get("resourceType") == "Patient"
                  and row.get("birthDate") == dob and row.get("active") is not False
                  and _CHART_ID.fullmatch(str(row.get("id") or ""))]
        if charts or "identifier" not in params:
            return charts, "identity_not_found"
    return [], "ecw_demographic_no_match" if completed_search else "ecw_demographic_search_unsupported"


async def resolve(practice: str, details: dict, payer: dict, day: str) -> tuple[dict | None, str]:
    if not prebooking_identity.network_participation.is_nmct_practice(practice):
        return None, "ecw_scope_not_authorized"
    if not ecw_backend.configured():
        return None, "ecw_not_configured"
    scope = prebooking_identity._scope(practice)
    try:
        chart_ids = await run_in_threadpool(store.chart_candidates, scope, details["member_id"],
                                            details["birth_date"], MAX_CHARTS + 1)
        local_status = "identity_not_found"
    except DatabaseError:
        chart_ids, local_status = [], "clinic_chart_lookup_unavailable"
    if len(chart_ids) > MAX_CHARTS:
        return None, "clinic_chart_lookup_limited"
    client_id, issuer = ecw_backend.settings()
    async with httpx.AsyncClient(timeout=3, follow_redirects=False, headers={"Prefer": "handling=strict"}) as client:
        token = await ecw_backend._access_token(client, client_id, issuer, prebooking_ecw_index.VALIDATE_SCOPES)
        chart_ids = {chart for chart in chart_ids if _CHART_ID.fullmatch(chart)}
        # A linked/imported chart is an address to read. Its DOB does not establish identity.
        first = await _validate(client, issuer, token, chart_ids, details, payer, day)
        if first[0] or first[1] == "identity_conflict":
            return first
        remote, status = await _demographic_search(client, issuer, token, details)
        if remote:
            second = await _validate(client, issuer, token, set(remote) - chart_ids, details, payer, day)
            if second[1] != "identity_not_found":
                return second
        if first[1] != "identity_not_found":
            return first
        return None, local_status if local_status != "identity_not_found" else status


async def _validate(client, issuer, token, refs, details, payer, day):
    results = await asyncio.gather(*(prebooking_ecw_index.validate_chart(
        client, issuer, token, chart, details, payer, day) for chart in sorted(refs)), return_exceptions=True)
    matches = [row for row in results if isinstance(row, dict) and row.get("member_id")]
    if len(matches) > 1:
        return None, "identity_conflict"
    if any(isinstance(row, Exception) for row in results):
        return None, "ecw_chart_read_unavailable"
    return (matches[0], "identity_verified") if matches else (None, "identity_not_found")
