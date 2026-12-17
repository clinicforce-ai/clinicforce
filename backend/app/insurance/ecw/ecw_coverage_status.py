"""Read whether insurance records exist on a confirmed eCW chart."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from time import monotonic
from typing import Literal

import httpx

from app.insurance import ecw_backend
from app.insurance.ecw.ecw_fields import _reference

CoverageStatus = Literal['empty', 'on_file', 'unavailable']
MAX_PATIENTS = 8
_CACHE_SECONDS = 120
_cache: OrderedDict[tuple[str, str, str], tuple[float, CoverageStatus]] = OrderedDict()


async def _read(client: httpx.AsyncClient, issuer: str, token: str, patient_id: str) -> CoverageStatus:
    with ecw_backend._stage('resource_search', resource='coverage', query_kind='patient', page=1) as facts:
        response = await client.get(f'{issuer}/Coverage', params={'patient': patient_id},
            headers={'Authorization': f'Bearer {token}', 'Accept': 'application/fhir+json'})
        facts['http_status'] = response.status_code
        bundle = await ecw_backend._response_json(response, 'eCW coverage status could not be read.')
    if bundle.get('resourceType') != 'Bundle' or bundle.get('type') != 'searchset':
        return 'unavailable'
    entries, links = bundle.get('entry', []), bundle.get('link', [])
    if not isinstance(entries, list) or not isinstance(links, list):
        return 'unavailable'
    for row in ecw_backend._entries(bundle):
        if (row.get('resourceType') == 'Coverage'
                and _reference(row.get('beneficiary')) == f'Patient/{patient_id}'):
            return 'on_file'
    # Only a complete, empty search can support the warning. Pagination,
    # unexpected patients and even outcome-only entries leave it unavailable.
    if (entries or ('total' in bundle and (type(bundle['total']) is not int or bundle['total'] != 0))
            or any(not isinstance(link, dict) or link.get('relation') == 'next' for link in links)):
        return 'unavailable'
    return 'empty'


async def statuses(practice_id: str, patient_ids: set[str], *,
                   transport: httpx.AsyncBaseTransport | None = None) -> dict[str, CoverageStatus]:
    result: dict[str, CoverageStatus] = dict.fromkeys(patient_ids, 'unavailable')
    try:
        client_id, issuer = ecw_backend.settings()
    except ecw_backend.EcwBackendError:
        return result
    pending = []
    now = monotonic()
    for patient_id in sorted(patient_ids):
        cached = _cache.get((practice_id, issuer, patient_id))
        if cached and cached[0] > now:
            result[patient_id] = cached[1]
        else:
            pending.append(patient_id)
    if not pending:
        return result

    async with httpx.AsyncClient(timeout=5, follow_redirects=False, transport=transport) as client:
        try:
            token = await asyncio.wait_for(
                ecw_backend._access_token(client, client_id, issuer, ('system/Coverage.read',)), 12)
        except (TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError):
            return result

        async def read_one(patient_id: str) -> None:
            try:
                status = await asyncio.wait_for(_read(client, issuer, token, patient_id), 3)
            except (TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError):
                return
            result[patient_id] = status
            if status != 'unavailable':
                key = (practice_id, issuer, patient_id)
                _cache[key] = (monotonic() + _CACHE_SECONDS, status)
                _cache.move_to_end(key)
                if len(_cache) > 1024:
                    _cache.popitem(last=False)

        for start in range(0, len(pending), 3):
            await asyncio.gather(*(read_one(patient_id) for patient_id in pending[start:start + 3]))
    return result
