"""Resolve patient-bound eligibility routes independently of the selected insurer.

Historical receipts supply identity and routing clues only. Current eligibility
must always be established independently before any financial decision.
"""
from __future__ import annotations

import asyncio
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo
from dataclasses import dataclass

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.core import object_store, prebooking_identity_store as store
from app.insurance import (commercial, identity, prebooking, prebooking_271, prebooking_ecw, prebooking_identity,
                           prebooking_medicare_alias, prebooking_requirements, stedi_payers)
from app.insurance.prebooking_transaction_lookup import ROOT, _dated_scope, conflict_reply, equivalent_receipts
from app.insurance.stedi_request_scope import same_request
from app.logs.collection_audit import collection_event
from app.insurance.prebooking_identity_correction import verified_birth_date_transposition


@dataclass(frozen=True)
class Candidate:
    payer_id: str | None
    payer_name: str | None
    details: dict
    prior: dict | None = None


def _receipt_candidate(payload: dict, details: dict, prior: dict | None = None) -> Candidate | None:
    if not isinstance(payload, dict) or payload.get('_ecw_response') or commercial.eligibility_errors(payload) or prebooking_271.rejection_rows(payload):
        return None
    medicare = stedi_payers.original_medicare_271(payload)
    if not payload.get('payerId') or not (payload.get('plans') or payload.get('benefitsInformation') or medicare and payload.get('x12')):
        return None
    if medicare and (not prebooking_requirements.mbi_format(details.get('member_id')) or details.get('relationship') == 'dependent'):
        return None
    inquiry = {**details, 'given_name': '', 'family_name': '', 'relationship': 'self'}
    if (raw_npis := prebooking_271.raw_provider_npis(payload)) and len(raw_npis) == 1:
        if (payload.get('provider') or {}).get('npi') not in (None, next(iter(raw_npis))):
            return None
        payload = prebooking_271.recover_self_subscriber(payload, inquiry, next(iter(raw_npis)))
        if payload.get('_prebooking_identity_conflict'):
            return None
    candidate = prebooking.fill_payer_name(payload, inquiry)
    if not (candidate.get('given_name') and candidate.get('family_name') and prebooking.matches_identity(payload, candidate)):
        candidate = prebooking_271.medicare_subscriber_identity(payload, inquiry) if medicare else None
        if not candidate:
            return None
    if any(details.get(key) and identity.normalized(details[key]) != identity.normalized(candidate.get(key))
           for key in ('given_name', 'family_name')):
        return None
    return Candidate('CMS' if medicare else str(payload['payerId']), None, prebooking_identity._projection({**candidate, **prebooking_identity._subscriber_suffix(payload)}), prior)


def retained_matches(practice: str, details: dict) -> list[Candidate]:
    rows = store.historical_responses(prebooking_identity._scope(practice), identity.normalized(details['member_id']), details['birth_date'])
    if len(rows) > store.MAX_CANDIDATES:
        raise ValueError('Identity evidence is ambiguous.')
    candidates = []
    for row in rows:
        if not row.get('object_key') or not row.get('digest') or not object_store.owns_staff_document(row['object_key'], row['practice_id'], row['id']):
            continue
        payload = object_store.verified_json(row['object_key'], row['digest'])
        if payload and (candidate := _receipt_candidate(payload, details)):
            candidates.append(candidate)
    return candidates



def card_matches(practice: str, details: dict) -> list[Candidate]:
    """Use exact card OCR tied to a confirmed clinic patient across insurer routes."""
    member = identity.normalized(details['member_id'])
    rows = store.intake_candidates(prebooking_identity._scope(practice), member, details['birth_date'])
    if len(rows) > store.MAX_CANDIDATES:
        raise ValueError('Card identity evidence is ambiguous.')
    candidates = []
    for row in rows:
        fields = row.get('fields') or {}
        first, last = row.get('given_name'), row.get('family_name')
        label = fields.get('payer')
        if (row.get('evidence_source') != 'card_ocr' or not row.get('id') or not first or not last
                or not isinstance(label, str) or not label.strip() or identity.normalized(label) in {"multiplan", "phcs", "claritev"}
                or identity.normalized(fields.get('member_id')) != member):
            continue
        printed = str(fields.get('member_name') or '').strip()
        if ',' in printed:
            family, given = printed.split(',', 1)
            printed = f'{given.strip()} {family.strip()}'
        if identity.normalized(printed) != identity.normalized(f'{first} {last}'):
            continue
        candidates.append(Candidate(None, label.strip(), {'given_name': first, 'family_name': last, 'relationship': 'self'}))
    return candidates


def original_medicare_label(value: str | None) -> bool:
    """Recognize only the explicit Original Medicare/card labels, never Advantage or supplement names."""
    return identity.normalized(value) in {
        'medicare', 'originalmedicare', 'medicarepartb', 'originalmedicarepartb', 'cms',
        'medicaretexas', 'medicaretx', 'medicareoftexas', 'medicareoftexaspartb',
        'medicaretexaspartb', 'medicaretxpartb', 'traditionalmedicare',
        'centersformedicaremedicaidservices', 'centersformedicareandmedicaidservices',
    }


def _same_coverage_responses(entries: list[dict]) -> bool:
    return equivalent_receipts([row['payload'] for row in entries])


def _same_visit_receipt(entry: dict, details: dict, route: dict, npi: str | None, day: str | None, *, provider: dict | None = None) -> bool:
    if not npi or not day:
        return False
    original = entry['request']
    try:
        service_dates = original.get('encounter', {}).get('dates')
        if not service_dates:
            submitted = datetime.fromisoformat(str(entry.get('submitted_at') or '').replace('Z', '+00:00'))
            if not submitted.tzinfo or submitted.astimezone(ZoneInfo(os.getenv('COMMERCIAL_PRACTICE_TIMEZONE', 'America/New_York'))).date().isoformat() != day:
                return False
        scoped = dict(details)
        # A prior member-only inquiry can be reused after its returned identity
        # corroborates the newly supplied name. Never erase conflicting names.
        if not original.get('dependent') and not (original.get('subscriber') or {}).get('name') and details.get('relationship') != 'dependent':
            scoped.update(given_name='', family_name='')
        expected = prebooking.request_body(scoped, route, provider or {'npi': npi, 'prebooking_pos': details.get('remote_pos')},
            service_date=day if service_dates else None)
        aliases = {ident: identity.normalized(route['stediId']) for ident in prebooking_requirements.route_ids(route)}
        return same_request(original, expected, aliases)
    except (ValueError, KeyError, TypeError):
        return False


async def _resolve_candidate(candidates: list[Candidate], details: dict, payer: dict | None, api_key: str,
                             *, npi: str | None = None, billing_npi: str | None = None, day: str | None = None, provider: dict | None = None):
    if not candidates or len({prebooking_identity._person_key(row.details) for row in candidates}) != 1:
        return None
    for candidate in candidates:
        if any(details.get(key) and identity.normalized(details[key]) != identity.normalized(candidate.details.get(key))
               for key in ('given_name', 'family_name')):
            return None
    routes = {}
    for candidate in candidates:
        identifier = candidate.payer_id
        label = candidate.payer_name
        if not identifier and original_medicare_label(label) and prebooking_requirements.mbi_format(details.get('member_id')):
            identifier = 'CMS'
        locator = (identifier, label)
        if locator not in routes:
            routes[locator] = await stedi_payers.search_payer(label or '', [identifier] if identifier else [], api_key)
        route = routes[locator]
        if (not route or identifier and not prebooking_requirements.route_contains(route, identifier)
                or stedi_payers.original_medicare_route(route) and (not prebooking_requirements.mbi_format(details.get('member_id'))
                    or candidate.details.get('relationship') == 'dependent')):
            return None
        if (route.get('transactionSupport') or {}).get('eligibilityCheck') not in {'SUPPORTED', 'ENROLLMENT_REQUIRED'}:
            return None
    resolved = list(routes.values())
    if any(not prebooking_requirements.same_route(resolved[0], route) for route in resolved[1:]):
        return None
    enriched = {**details, **candidates[0].details, 'payer_id': resolved[0]['stediId']}
    required_npi = (billing_npi or npi) if stedi_payers.original_medicare_route(resolved[0]) else npi
    exact = [c.prior for c in candidates if c.prior and _same_visit_receipt(c.prior, enriched, resolved[0], required_npi, day, provider=provider)]
    # Preserve a conflict between distinct substantive exact responses, even
    # when a prior member-only request was subsequently bound to its names.
    if exact:
        scope = prebooking.request_body(enriched, resolved[0],
            provider or {'npi': required_npi, 'prebooking_pos': enriched.get('remote_pos')}, service_date=day)
        if not _same_coverage_responses(exact):
            enriched['_prebooking_prior_general_reply'] = {
                **conflict_reply([row['payload'] for row in exact]), '_scope': scope}
        else:
            payload = max(exact, key=lambda row: str(row.get('submitted_at') or ''))['payload']
            payload = prebooking_271.recover_self_subscriber(payload, enriched, required_npi)
            if ((payload.get('provider') or {}).get('npi') == required_npi and prebooking_requirements.same_payer(payload, resolved[0])
                    and prebooking.matches_identity(payload, enriched)):
                enriched['_prebooking_prior_general_reply'] = {'outcome': 'complete', 'http_status': 200,
                    'payload': prebooking_requirements.bind_route(payload, resolved[0]), 'submission_state': 'reconciled',
                    '_scope': scope}
    return enriched, resolved[0]


def consume_prior(details: dict, payer: dict, provider: dict, day: str | None) -> dict | None:
    """A preflight receipt marker cannot cross a changed request scope."""
    from app.insurance import prebooking_bootstrap

    prior = details.pop('_prebooking_prior_general_reply', None)
    if not prior or not prior.get('_scope'):
        return None
    expected = prebooking.request_body(details, payer, provider, service_date=day or prebooking_bootstrap.today())
    aliases = {identifier: identity.normalized(payer['stediId']) for identifier in prebooking_requirements.route_ids(payer)}
    if not same_request(prior['_scope'], expected, aliases):
        return None
    payload = prior.get('payload') or {}
    if (prior.get('outcome') == 'retained_receipt_conflict'
            or (payload.get('provider') or {}).get('npi') == provider['npi']
            and prebooking_requirements.same_payer(payload, payer) and prebooking.matches_identity(payload, details)):
        return {key: value for key, value in prior.items() if key != '_scope'}
    return None


async def retained(practice: str, details: dict, payer: dict | None, api_key: str):
    if not details.get('member_id') or not details.get('birth_date'):
        return None
    try:
        sources = await asyncio.gather(
            asyncio.wait_for(run_in_threadpool(retained_matches, practice, details), 2.8),
            asyncio.wait_for(run_in_threadpool(card_matches, practice, details), 2.8), return_exceptions=True)
        if any(isinstance(source, ValueError) for source in sources):
            return None
        candidates = [candidate for source in sources if isinstance(source, list) for candidate in source]
        return await asyncio.wait_for(_resolve_candidate(candidates, details, payer, api_key), 4)
    except (TimeoutError, httpx.HTTPError, DatabaseError, BotoCoreError, ClientError, ValueError, TypeError, KeyError, RuntimeError):
        collection_event('prebooking_recovery_attempt', stage='identity', source='cross_payer_retained', outcome='unavailable')
        return None


async def verified_chart(policy: dict, details: dict, payer: dict, api_key: str):
    if (not policy or not policy.get('insurer_text') or not policy.get('source')
            or identity.normalized(policy.get('member_id')) != identity.normalized(details.get('member_id'))):
        return None
    candidate = Candidate(None, policy['insurer_text'], prebooking_identity._projection(policy))
    try:
        return await asyncio.wait_for(_resolve_candidate([candidate], details, payer, api_key), 4)
    except (TimeoutError, httpx.HTTPError, ValueError, TypeError, KeyError):
        return None


async def recovery_candidate(practice, details, payer, api_key, rendering_npi, billing_npi, day, *, budget, allow_pattern, confirm_birth_date):
    candidate = await retained(practice, details, payer, api_key)
    if candidate and (not prebooking_requirements.same_route(candidate[1], payer)
            or any(candidate[0].get(field) and not details.get(field) for field in
                   ("given_name", "family_name", "subscriber_given_name", "subscriber_family_name"))):
        return candidate
    return await asyncio.wait_for(recent_receipts(details, payer, api_key,
        {npi for npi in (rendering_npi, billing_npi) if npi}, allow_pattern=allow_pattern,
        npi=rendering_npi, billing_npi=billing_npi, day=day, confirm_birth_date=confirm_birth_date), budget)


async def chart_route(practice: str, details: dict, payer: dict | None, api_key: str, day: str):
    """Read an independently exact indexed or live chart policy without assuming its payer."""
    from app.insurance import prebooking_ecw_index, prebooking_live_identity

    if not prebooking_identity.network_participation.is_nmct_practice(practice) or not prebooking_ecw.ecw_backend.configured():
        return None
    for search in (prebooking_ecw_index.resolve, prebooking_live_identity.resolve):
        try:
            policy, outcome = await asyncio.wait_for(search(practice, details, None, day), 8)
            if outcome == 'identity_conflict':
                return None
            if policy:
                return await verified_chart(policy, details, payer, api_key)
        except (TimeoutError, httpx.HTTPError, prebooking_ecw.ecw_backend.EcwBackendError, DatabaseError, ValueError, TypeError, KeyError):
            continue
    return None


def member_pattern(member_id: str) -> str | None:
    # Preserve a literal issuer prefix and the rest of the format, rather than
    # treating numeric or overlapping identifiers as a route claim. Aetna
    # documents W IDs; BCBS documents three-character alpha/alphanumeric
    # prefixes and exceptions. Neither rule alone proves an individual's payer.
    value = member_id.upper().strip()
    prefix = re.match(r'[A-Z]{1,3}(?=[0-9])', value)
    if not prefix or not re.fullmatch(r'[A-Z0-9-]{6,24}', value):
        return None
    return prefix[0] + ''.join('A' if ch.isalpha() else '9' if ch.isdigit() else ch for ch in value[len(prefix[0]):])


async def _cohort_route(reader, cohorts: dict, details: dict, payer: dict, api_key: str, allowed_npis: set[str]):
    # A single route, multiple *distinct* verified persons, and a rejection on
    # the selected route can justify one corrected inquiry. Never pick the
    # leading route in a mixed-format cohort or assert coverage from the cohort.
    if len(cohorts) != 1:
        return None
    identifier, samples = next(iter(cohorts.items()))
    if len(samples) < 5:
        return None
    route = await stedi_payers.search_payer('', [identifier], api_key)
    if (not route or not prebooking_requirements.route_contains(route, identifier) or prebooking_requirements.same_route(route, payer)
            or stedi_payers.original_medicare_route(route) or (route.get('transactionSupport') or {}).get('eligibilityCheck') != 'SUPPORTED'):
        return None
    verified = 0
    for indexed_member, receipt in list(samples.items())[:8]:
        request = await reader.get(f'{ROOT}/{receipt}/v4/request')
        request.raise_for_status()
        original = request.json()['document']
        subscriber = original.get('subscriber') or {}
        person = original.get('dependent') or subscriber
        if ((original.get('provider') or {}).get('npi') not in allowed_npis
                or not prebooking_requirements.route_contains(route, original.get('payerId'))
                or identity.normalized(subscriber.get('memberId')) != indexed_member):
            continue
        sample = {'member_id': subscriber.get('memberId'), 'birth_date': identity.birth_date(person.get('dateOfBirth')),
                  'relationship': 'self', 'given_name': '', 'family_name': ''}
        if not sample['birth_date']:
            continue
        result = await reader.get(f'{ROOT}/{receipt}/v4/response')
        result.raise_for_status()
        payload = result.json()['document']
        if ((payload.get('provider') or {}).get('npi') in allowed_npis and prebooking_requirements.same_payer(payload, route)
                and _receipt_candidate(payload, sample)):
            verified += 1
        if verified >= 5:
            collection_event('prebooking_recovery_attempt', stage='identity', source='cross_payer_identifier_cohort', outcome='matched', count=verified)
            return {**details, 'payer_id': route['stediId'], '_prebooking_route_recovery_outcome': 'historical_format_corroborated'}, route
    return None



async def recent_receipts(details: dict, payer: dict, api_key: str, allowed_npis: set[str], *, allow_pattern: bool = False,
                          npi: str | None = None, billing_npi: str | None = None, day: str | None = None,
                          selected_only: bool = False, provider: dict | None = None, route_day_only: bool = False,
                          confirm_birth_date: bool = False):
    """Search bounded manager history, binding any result to practice providers.

    A member format alone cannot establish a patient's identity. Only a returned
    named subscriber/dependent with matching DOB and member may seed recovery.
    """
    if (not details.get('member_id') or not details.get('birth_date') or not allowed_npis
            or route_day_only and (not day or not npi)):
        return None
    candidates = []
    number = identity.normalized(details['member_id'])
    pattern = member_pattern(details['member_id']) if allow_pattern else None
    cohorts = {}
    attempts = []
    alias_rows = []
    search_alias = (not route_day_only and (not payer or stedi_payers.original_medicare_route(payer))
                    and prebooking_medicare_alias.names_needed(details))
    try:
        params = {'pageSize': 100}
        async with httpx.AsyncClient(timeout=httpx.Timeout(4, connect=2), headers={'Authorization': api_key}) as reader:
            for _ in range(20):
                response = await reader.get(ROOT, params=params)
                response.raise_for_status()
                data = response.json()
                if not isinstance(data.get('items'), list):
                    return None
                for row in data['items']:
                    receipt = row.get('id') or ''
                    if (row.get('isTest') or not re.fullmatch(r'ec_[A-Za-z0-9-]{1,80}', receipt)
                            or (row.get('provider') or {}).get('npi') not in allowed_npis):
                        continue
                    if selected_only and row.get('payerId') and not prebooking_requirements.route_contains(payer, row['payerId']):
                        continue
                    member = row.get('subscriberMemberId') or ''
                    indexed_member = identity.normalized(member)
                    if indexed_member != number:
                        recorded_birth = identity.birth_date(row.get('subscriberDateOfBirth'))
                        if search_alias and (not recorded_birth or recorded_birth == details['birth_date']):
                            alias_rows.append(row)
                        identifier = row.get('payerId')
                        if pattern and identifier and member_pattern(member) == pattern:
                            cohort = cohorts.setdefault(identifier, {})
                            if len(cohort) < 12:
                                cohort.setdefault(indexed_member, receipt)
                        continue
                    request = await reader.get(f'{ROOT}/{receipt}/v4/request')
                    request.raise_for_status()
                    original = request.json()['document']
                    if ((original.get('provider') or {}).get('npi') not in allowed_npis
                            or identity.normalized((original.get('subscriber') or {}).get('memberId')) != number
                            or selected_only and not prebooking_requirements.route_contains(payer, original.get('payerId'))):
                        continue
                    original_person = original.get('dependent') or original.get('subscriber') or {}
                    if route_day_only and ((original.get('provider') or {}).get('npi') != npi
                            or identity.birth_date(original_person.get('dateOfBirth')) != details['birth_date']
                            or _dated_scope(original, day, submitted_at=str(row.get('submittedAt') or row.get('createdAt') or '')) is None):
                        continue
                    result = await reader.get(f'{ROOT}/{receipt}/v4/response')
                    result.raise_for_status()
                    payload = result.json()['document']
                    if payload.get('id') not in (None, receipt) or ((payload.get('provider') or {}).get('npi') not in allowed_npis and
                            not (stedi_payers.original_medicare_271(payload) and
                                 prebooking_271.raw_provider_npis(payload) == {(original.get('provider') or {}).get('npi')})):
                        continue
                    prior = {'request': original, 'payload': {**payload, 'id': receipt}, 'submitted_at': row.get('submittedAt') or row.get('createdAt')}
                    attempts.append(prior)
                    if candidate := _receipt_candidate(payload, details, prior):
                        if not route_day_only or ((payload.get('provider') or {}).get('npi') == npi
                                and prebooking_271.raw_provider_npis(payload) <= {npi}
                                and prebooking.evaluate(payload, {**details, **candidate.details}, day)['status'] == 'active_today'):
                            candidates.append(candidate)
                    if len(candidates) > store.MAX_CANDIDATES:
                        return None
                token = data.get('nextPageToken')
                if not token:
                    if candidates:
                        resolved = await _resolve_candidate(candidates, details, payer, api_key, npi=npi, billing_npi=billing_npi, day=day, provider=provider)
                        if route_day_only:
                            if not resolved or any(not prebooking_requirements.route_contains(resolved[1], row.prior['request'].get('payerId')) for row in candidates):
                                return None
                            # The route search filters coverage statuses. Financial reuse must reconcile all exact replies.
                            resolved[0].pop('_prebooking_prior_general_reply', None)
                            resolved[0]['_prebooking_route_recovery_outcome'] = 'exact_date_bound_route'
                        return resolved
                    if confirm_birth_date and payer and verified_birth_date_transposition(attempts, details, payer):
                        details['_prebooking_birth_date_correction'] = 'month_day_swap_verified'
                        collection_event('prebooking_recovery_attempt', stage='identity', source='birth_date_transposition',
                                         outcome='confirmation_required')
                    if alias_rows:
                        aliases = await prebooking_medicare_alias.manager_matches(reader, alias_rows, details, api_key, allowed_npis)
                        if aliases:
                            # These are name candidates for a fresh CMS check, never
                            # receipts or coverage evidence from the other plan.
                            return await _resolve_candidate([Candidate('CMS', None, item) for item in aliases], details, payer, api_key)
                    if allow_pattern:
                        alternate = await _cohort_route(reader, cohorts, details, payer, api_key, allowed_npis)
                        if alternate and not any(_same_visit_receipt(row, details, alternate[1], npi, day) for row in attempts):
                            return alternate
                    return None
                if token == params.get('pageToken'):
                    return None
                params['pageToken'] = token
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return None
    return None


async def current_chart_candidate(practice: str, bound: dict, payer: dict, api_key: str,
                                  day: str, rendering_npi: str, billing_npi: str | None):
    """With an independently payer-bound identity, find a unique current chart policy.

    The previous (possibly expired) member ID must not filter this search.
    The chart identifies the new policy; it cannot establish payer coverage.
    """
    if not prebooking_identity.network_participation.is_nmct_practice(practice) or not prebooking_ecw.ecw_backend.configured():
        return None
    try:
        policy = await asyncio.wait_for(prebooking_ecw._demographic_policy({**bound, 'member_id': '', '_replace_inactive_policy': True}, None, day), 10)
        if not policy or not policy.get('source') or not policy.get('member_id') or not policy.get('insurer_text'):
            return None
        if policy.get('multiple') and (policy.get('order') != 1 or not policy.get('other_policies')
                or len(policy['other_policies']) + 1 != policy.get('active_count')):
            return None
        if any(identity.normalized(policy.get(key)) != identity.normalized(bound.get(key)) for key in ('given_name', 'family_name')):
            return None
        if identity.normalized(policy['member_id']) == identity.normalized(bound.get('member_id')) and prebooking_ecw.matches_payer(policy['insurer_text'], payer):
            return None
        revised = {**bound, 'member_id': policy['member_id'], **prebooking_identity._projection(policy)}
        # The prior provider-bound receipt belongs to a different policy. Never
        # carry it into a new member/route inquiry.
        revised.pop('_prebooking_prior_general_reply', None)
        alternate = await verified_chart(policy, revised, payer, api_key)
        if not alternate:
            return None
        current, route = alternate
        existing = await asyncio.wait_for(recent_receipts(current, route, api_key,
            {npi for npi in (rendering_npi, billing_npi) if npi}, npi=rendering_npi, billing_npi=billing_npi, day=day), 22)
        if existing and existing[0].get('_prebooking_prior_general_reply') and prebooking_requirements.same_route(existing[1], route):
            current = existing[0]
        current['_recovered_ecw_policy'] = policy
        collection_event('prebooking_recovery_attempt', stage='identity', source='current_chart_policy_after_inactive', outcome='matched')
        return current, route
    except (TimeoutError, httpx.HTTPError, prebooking_ecw.ecw_backend.EcwBackendError, DatabaseError, TypeError, KeyError, ValueError):
        collection_event('prebooking_recovery_attempt', stage='identity', source='current_chart_policy_after_inactive', outcome='unavailable')
        return None


# Documented product conventions are hypotheses, never a patient's payer assignment.
# Every actual route must be corroborated by independent patient or verified
# practice receipt/cohort evidence and the Stedi medical eligibility directory.
_ROUTE_GUIDANCE = (
    ('blue', 'BCBS/BlueCard uses three-character alpha/alphanumeric prefixes, with product exceptions; use the full ID and verify the actual home plan.', 'https://www.bcbstx.com/docs/provider/tx/claims/bluecard/bluecard-program-prov-manual.pdf#page=10'),
    ('aetna', 'Aetna has W identifiers and a 12-digit Medicare Advantage format beginning 10; use the full card and actual plan details.', 'https://www.aetna.com/document-library/health-care-professionals/newsletters-news/verify-member-eligibility.pdf#page=1'),
    ('unitedhealthcare', 'UHC AARP supplement uses eleven digits and preserves leading zeros; the product-specific eligibility route is 36273, subject to current directory support.', 'https://www.uhcprovider.com/content/dam/provider/docs/public/resources/edi/EDI-270-271-Companion-Guide-AARP-005010X279A1.pdf#page=13'),
    ('cigna', 'Cigna Payer Solutions can carry alternate IDs and two-digit member suffixes; match the actual product and do not apply behavioral-only suffix exceptions to medical.', 'https://static.cigna.com/assets/chcp/pdf/resourceLibrary/usingIdCards/CignaHealthcareIDCard_2026_Brochure.pdf#page=25'),
    ('humana', 'Humana IDs may be a letter and eight digits or nine digits, with product-specific suffixes; this overlaps other issuers.', 'https://assets.humana.com/is/content/humana/FINAL_773902ALL0725-A_2026_ProviderManual-Delegated_formattedpdf#page=7'),
    ('wellpoint', 'Texas Amerigroup-to-Wellpoint changed the EDI routing ID while preserving member IDs; verify the eligibility directory aliases separately from claims routing.', 'https://www.provider.wellpoint.com/docs/gpp/TX_FAQs.pdf#page=3'),
    ('hpi', 'HPI may administer eligibility when another network logo appears on the card; verify the actual administrator.', 'https://hpitpa.com/your-resources/for-providers/patient-check-in-support/'),
    ('healthsmart', 'HealthSmart card identifiers can reflect the administering organization or network; verify the specific plan and administrator from patient-bound evidence.', 'https://healthsmartnetworksolutions.com/provider/providers'),
    ('baylor', 'Baylor Scott & White member IDs may change when plans renew; use current card and verify the current eligibility directory route.', 'https://www.bswhealthplan.com/SiteCollectionDocuments/Member-Info/Understanding-your-member-ID-card.pdf#page=1'),
    ('multiplan', 'MultiPlan/PHCS is a network and does not itself establish the eligibility payer or administrator.', 'https://www.claritev.com/support/members/'),
    ('medicaid', 'Texas Medicaid uses a nine-digit state recipient identifier; managed-care eligibility can require both state and MCO card information. The format alone does not determine the responsible eligibility payer.', 'https://www.tmhp.com/sites/default/files/microsites/provider-manuals/tmppm/html/TMPPM/2_12_Medicaid_Managed_Care/2_12_Medicaid_Managed_Care.htm'),
    ('medicare', 'Only a correctly formatted Medicare Beneficiary Identifier with independently verified Original Medicare should route to CMS/HETS; check Medicare Advantage, MSP and Medicaid separately.', 'https://www.cms.gov/training-education/partner-outreach-resources/new-medicare-card/medical-beneficiary-identifiers-mbis'),
)


def routing_hypotheses(details: dict, payer: dict) -> list[dict]:
    name = str(payer.get('displayName') or '').casefold()
    concerns = [{'hypothesis': text, 'source': source} for marker, text, source in _ROUTE_GUIDANCE if marker in name]
    if ('blue' in name and re.fullmatch(r'W[0-9]{9}', details.get('member_id') or '', re.I)):
        concerns.append({'hypothesis': 'A W-prefixed format is used by Aetna, but may overlap other products. Investigate independent historical/clinic evidence and current policy identity before correcting route.',
                         'source': 'https://www.aetna.com/content/dam/aetna/pdfs/aetnacom/healthcare-professionals/assets/documents/eligibility.pdf#page=2'})
    return concerns
