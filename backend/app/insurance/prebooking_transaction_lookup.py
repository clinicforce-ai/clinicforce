"""Read recent exact eligibility receipts to reconcile interrupted submissions."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re

import httpx

from app.insurance import identity
from app.insurance.stedi_request_scope import same_request

ROOT = 'https://manager.us.stedi.com/2024-04-01/eligibility-manager/eligibility-checks'


async def reconcile(client, body, *, reserved_at: str, aliases: dict | None = None):
    """No POST. Require a unique exact manager receipt within this submission window."""
    settings = getattr(client, 'settings', None)
    if not settings or settings.mode != 'production' or not settings.api_key or client.transport is not None:
        return None
    try:
        cutoff = datetime.fromisoformat(reserved_at.replace('Z', '+00:00'))
        if cutoff.tzinfo is None:
            return None
    except (ValueError, TypeError, AttributeError):
        return None
    latest = cutoff + timedelta(minutes=15)
    params, found, seen = {'pageSize': 100}, [], set()
    subscriber = body.get('subscriber') or {}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(4, connect=2), headers={'Authorization': settings.api_key}) as reader:
            for _ in range(4):
                result = await reader.get(ROOT, params=params)
                result.raise_for_status()
                data = result.json()
                for row in data.get('items') or []:
                    receipt = row.get('id') or ''
                    if (row.get('isTest') or receipt in seen or not re.fullmatch(r'ec_[A-Za-z0-9-]{1,80}', receipt)
                            or (row.get('provider') or {}).get('npi') != (body.get('provider') or {}).get('npi')
                            or identity.normalized(row.get('subscriberMemberId')) != identity.normalized(subscriber.get('memberId'))
                            or identity.birth_date(row.get('subscriberDateOfBirth')) != identity.birth_date(subscriber.get('dateOfBirth'))):
                        continue
                    seen.add(receipt)
                    try:
                        submitted = datetime.fromisoformat(str(row.get('submittedAt') or row.get('createdAt') or '').replace('Z', '+00:00'))
                        if not submitted.tzinfo or not cutoff <= submitted <= latest:
                            continue
                    except (ValueError, TypeError):
                        continue
                    original = await reader.get(f'{ROOT}/{receipt}/v4/request')
                    original.raise_for_status()
                    if not same_request(original.json()['document'], body, aliases):
                        continue
                    response = await reader.get(f'{ROOT}/{receipt}/v4/response')
                    response.raise_for_status()
                    payload = response.json()['document']
                    if isinstance(payload, dict) and payload.get('id') in (None, receipt):
                        found.append({**payload, 'id': receipt})
                token = data.get('nextPageToken')
                if not token:
                    break
                if token == params.get('pageToken'):
                    return None
                params['pageToken'] = token
            else:
                return None  # A partial history scan cannot establish receipt uniqueness.
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return None
    if len(found) == 1:
        return {'outcome': 'complete', 'http_status': 200, 'payload': found[0], 'submission_state': 'reconciled'}
    return None
