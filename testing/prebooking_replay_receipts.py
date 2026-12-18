"""Private, read-only archive loading and exact historical request comparison."""
from __future__ import annotations

import hashlib
import json
from pathlib import PurePosixPath

import boto3
import httpx
from botocore.exceptions import ClientError

from app.core import object_store
from app.insurance.stedi_request_scope import same_request
from app.insurance import identity, stedi_payers, stedi_cob, stedi_discovery


async def canonical_routes(receipts, payer, api_key, transport):
    """Only directory-confirmed aliases of one medical route are equivalent."""
    identifiers = {payer.get('stediId'), *(asked.get('payerId') for asked, _ in receipts)} - {None}
    routes = {}
    for identifier in sorted(identifiers):
        try:
            item = await stedi_payers.search_payer('', [identifier], api_key, transport=transport)
        except (httpx.HTTPError, ValueError):
            continue
        if item and identifier in {item.get('stediId'), item.get('primaryPayerId')}:
            routes[identity.normalized(identifier)] = identity.normalized(item['stediId'])
    return routes



def archive_candidates(saved_key, entries=None):
    """Only enumerate the saved case's exact private prefix; explicit scoped keys
    also work when the production task role cannot list S3 objects."""
    prefix = str(PurePosixPath(saved_key).parent.parent) + '/'
    if entries is not None:
        return [entry for entry in entries if entry.get('key', '').startswith(prefix)], 'provided_index'
    try:
        pages = boto3.client('s3').get_paginator('list_objects_v2').paginate(
            Bucket=object_store.S3_BUCKET, Prefix=prefix)
        return [{'key': row['Key']} for page in pages for row in page.get('Contents', [])
                if row['Key'].startswith(prefix) and row['Key'].endswith('/source.bin')], 'listed'
    except ClientError:
        return [], 'archive_listing_unavailable'


def load_case_archives(practice, saved_key, entries, original_request, transaction_pointers=()):
    candidates, listing = archive_candidates(saved_key, entries)
    receipts, other, outcomes, verified_objects = [], [], [], {}
    for index, entry in enumerate(candidates):
        alias = f'archive_{index + 1}'
        try:
            raw = object_store.get_object_bytes(entry['key'])
            if entry.get('sha256') and hashlib.sha256(raw).hexdigest() != entry['sha256']:
                outcomes.append({'alias': alias, 'status': 'checksum_mismatch'})
                continue
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                continue
            if entry.get("sha256"):
                verified_objects[entry["key"]] = payload
            # Non-eligibility archives need a checksum-bound original request and
            # response envelope; an isolated discovery result cannot be replayed.
            if entry.get('sha256') and payload.get('url') in {stedi_cob.URL, stedi_discovery.URL}:
                if isinstance(payload.get('request'), dict) and isinstance(payload.get('response'), dict):
                    other.append((payload['url'], payload['request'], payload['response'], payload.get('http_status', 200)))
                    outcomes.append({'alias': alias, 'status': 'verified_transaction'})
                    continue
            asked = original_request(practice, payload)
            if asked:
                receipts.append((asked, payload))
                outcomes.append({'alias': alias, 'status': 'manager_raw_checksum_verified'})
            else:
                outcomes.append({'alias': alias, 'status': 'original_request_unavailable'})
        except (ClientError, httpx.HTTPError, ValueError, KeyError, TypeError):
            outcomes.append({'alias': alias, 'status': 'archive_unavailable'})
    # Saved clinical workflow attempts link the exact archived original request
    # and response; compare the request with its recorded fingerprint too.
    for endpoint, pointer in transaction_pointers:
        request = verified_objects.get(pointer.get('request_object_key'))
        response = verified_objects.get(pointer.get('response_object_key'))
        if not request or not response or hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest() != pointer.get('fingerprint'):
            outcomes.append({'status': 'transaction_pointer_unverified'})
            continue
        if endpoint == stedi_discovery.URL and (not pointer.get('discovery_id') or response.get('discoveryId') != pointer['discovery_id']):
            outcomes.append({'status': 'discovery_receipt_unbound'})
            continue
        if endpoint == stedi_cob.URL and pointer.get('state') != 'complete':
            continue
        other.append((endpoint, request, response, pointer.get('http_status', 200)))
        outcomes.append({'status': 'verified_discovery' if endpoint == stedi_discovery.URL else 'verified_coordination'})
    return receipts, other, {'archive_index': listing, 'archive_candidates': outcomes}


def discovery_provider(primary, other_receipts, inputs, source, details, day):
    """Bind a saved discovery-derived candidate to its exact original request.

    This recovers the requested provider scope only; it does not establish
    participation or cost-sharing terms for the provider.
    """
    def person_matches(body):
        person = body.get('dependent') or body.get('subscriber') or {}
        return (identity.birth_date(person.get('dateOfBirth')) == details.get('birth_date')
                and identity.normalized(person.get('firstName')) == identity.normalized(details.get('given_name'))
                and identity.normalized(person.get('lastName')) == identity.normalized(details.get('family_name')))
    providers = set()
    for url, asked, response, status in other_receipts:
        if (url != stedi_discovery.URL or status != 200 or response.get('status') != 'COMPLETE'
                or not person_matches(asked) or identity.birth_date((asked.get('encounter') or {}).get('dateOfService')) != day
                or primary not in (response.get('items') or []) or not stedi_discovery.automatic_match(primary, inputs, source)):
            continue
        npi = (asked.get('provider') or {}).get('npi')
        if npi in {(source.get('rendering_provider') or {}).get('npi'), (source.get('billing_provider') or {}).get('npi')} and npi:
            providers.add(npi)
    return next(iter(providers)) if len(providers) == 1 else None
