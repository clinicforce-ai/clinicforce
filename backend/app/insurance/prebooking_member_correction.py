"""Recover a mistyped commercial member ID from independently verified prior visits."""
from __future__ import annotations

import asyncio
import re

import httpx
from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.core import patient_store
from app.insurance import identity, prebooking, prebooking_271, prebooking_patient_route, prebooking_requirements
from app.insurance.prebooking_transaction_lookup import ROOT
from app.logs.collection_audit import collection_event


MAX_PRIOR_JOBS = 50


def _prior_jobs(practice: str, owner: str, dob: str, day: str) -> list[dict]:
    with patient_store._connection() as db:
        db.execute("SET LOCAL statement_timeout = '2000ms'")
        return db.execute("""SELECT result, checkpoint FROM prebooking_recovery_jobs
            WHERE practice_id=%s AND owner_id=%s AND portal=false AND state='complete' AND expires_at>now()
                AND result->>'patient_birth_date'=%s AND result->>'checked_on'=%s
                AND result->>'eligibility_verification'='verified_active'
            ORDER BY expires_at DESC LIMIT %s""", (practice, owner, dob, day, MAX_PRIOR_JOBS + 1)).fetchall()


def one_typo(entered: str, verified: str) -> bool:
    """One substitution, adjacent transposition or missing/extra character."""
    if not all(re.fullmatch(r"[a-z0-9]{6,80}", value) for value in (entered, verified)):
        return False
    if len(entered) == len(verified):
        differences = [i for i, (a, b) in enumerate(zip(entered, verified)) if a != b]
        return (len(differences) == 1 or len(differences) == 2 and differences[1] == differences[0] + 1
                and entered[differences[0]] == verified[differences[1]]
                and entered[differences[1]] == verified[differences[0]])
    short, long = sorted((entered, verified), key=len)
    if len(long) != len(short) + 1:
        return False
    return any(long[:i] + long[i + 1:] == short for i in range(len(long)))


def select_prior(rows: list[dict], details: dict, payer: dict) -> tuple[dict, set[str]] | None:
    """A unique same-owner, same-visit, independently registered policy must exist."""
    if len(rows) > MAX_PRIOR_JOBS:
        return None
    member = identity.normalized(details.get('member_id'))
    candidates = {}
    for row in rows:
        result = row.get('result') or {}
        scope = (row.get('checkpoint') or {}).get('planning_scope') or {}
        registration = result.get('patient_registration') or {}
        previous = identity.normalized(registration.get('member_id'))
        names = {field: result.get(f'patient_{field}') for field in ('given_name', 'family_name')}
        if (not previous or not one_typo(member, previous) or scope.get('verified_member') != previous
                or scope.get('member_id') != previous or result.get('patient_birth_date') != details['birth_date']
                or result.get('eligibility_verification') != 'verified_active'
                or (result.get('coverage') or {}).get('status') != 'active_today'
                or not prebooking_requirements.route_contains(payer, result.get('payer_route_id'))
                or registration.get('relationship') not in {'self', 'Self', '18'} or not all(names.values())
                or any(details.get(field) and identity.normalized(details[field]) != identity.normalized(names[field]) for field in names)):
            continue
        key = (previous, *(identity.normalized(names[field]) for field in names))
        candidate = {**details, **names, 'member_id': registration['member_id']}
        receipts = {rid for rid in result.get('check_ids') or [] if isinstance(rid, str) and re.fullmatch(r'ec_[A-Za-z0-9-]{1,80}', rid)}
        previous_entry = candidates.setdefault(key, (candidate, set()))
        previous_entry[1].update(receipts)
    if len(candidates) != 1:
        return None
    return next(iter(candidates.values()))


async def recover(practice: str, owner: str, details: dict, payer: dict, provider: dict,
                  api_key: str, day: str) -> tuple[dict, dict] | None:
    """Use verified earlier payer-returned names and the actual corrected member, never fabricated values."""
    if not owner or details.get('relationship') == 'dependent' or not provider.get('npi'):
        return None
    try:
        rows = await run_in_threadpool(_prior_jobs, practice, owner, details['birth_date'], day)
        selected = select_prior(rows, details, payer)
        if not selected:
            return None
        corrected, receipts = selected
        if not receipts or len(receipts) > 12:
            return None
        npi = provider['npi']
        async with httpx.AsyncClient(timeout=httpx.Timeout(5, connect=2), headers={'Authorization': api_key}) as reader:
            async def read(receipt: str):
                request, response = await asyncio.gather(reader.get(f'{ROOT}/{receipt}/v4/request'), reader.get(f'{ROOT}/{receipt}/v4/response'))
                request.raise_for_status()
                response.raise_for_status()
                original, payload = request.json()['document'], response.json()['document']
                subscriber = original.get('subscriber') or {}
                if (original.get('dependent') or (original.get('provider') or {}).get('npi') != npi
                        or not prebooking_requirements.route_contains(payer, original.get('payerId'))
                        or identity.normalized(subscriber.get('memberId')) != identity.normalized(corrected['member_id'])
                        or identity.birth_date(subscriber.get('dateOfBirth')) != corrected['birth_date']
                        or payload.get('id') not in (None, receipt) or not prebooking_requirements.same_payer(payload, payer)
                        or (payload.get('provider') or {}).get('npi') != npi or not prebooking_271.raw_provider_npis(payload) <= {npi}):
                    return None
                payload = {**payload, 'id': receipt}
                prior = {'request': original, 'payload': payload}
                candidate = prebooking_patient_route._receipt_candidate(payload, corrected, prior)
                if not candidate or prebooking.evaluate(payload, corrected, day)['status'] != 'active_today':
                    return None
                return candidate
            matches = [item for item in await asyncio.gather(*(read(rid) for rid in sorted(receipts)), return_exceptions=True)
                       if isinstance(item, prebooking_patient_route.Candidate)]
        # A prefix edit changes the issuing product clue. Corroborate it with
        # distinct general and service receipts from the same verified patient.
        scopes = {tuple(sorted((item.get('system'), item.get('value')) for item in
                               candidate.prior['request']['encounter'].get('services') or [])) for candidate in matches}
        if not matches or (identity.normalized(details['member_id'])[:3] != identity.normalized(corrected['member_id'])[:3]
                and len(scopes) < 2):
            return None
        result = await prebooking_patient_route._resolve_candidate(matches, corrected, payer, api_key,
            npi=npi, day=day, provider=provider)
        if not result or not prebooking_requirements.same_route(result[1], payer):
            return None
        # Undated prior requests require the existing Manager date-binding
        # lookup before the agent may reuse benefits for the current visit.
        if not result[0].get('_prebooking_prior_general_reply'):
            dated = await prebooking_patient_route.recent_receipts(corrected, payer, api_key, {npi}, npi=npi, day=day, provider=provider)
            if dated and dated[0].get('_prebooking_prior_general_reply') and prebooking_requirements.same_route(dated[1], payer):
                result = dated
        result[0].update(_prebooking_member_id_recovery_outcome='corrected_prior_receipts', _prebooking_identity_recovery_outcome='matched')
        collection_event('prebooking_recovery_attempt', stage='identity', source='prior_verified_member_correction', outcome='matched', count=len(matches))
        return result
    except (httpx.HTTPError, DatabaseError, ValueError, TypeError, KeyError, TimeoutError, RuntimeError):
        collection_event('prebooking_recovery_attempt', stage='identity', source='prior_verified_member_correction', outcome='unavailable')
        return None
