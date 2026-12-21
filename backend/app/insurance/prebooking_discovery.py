"""One unsaved Stedi demographic discovery, with exact patient and policy checks."""

from __future__ import annotations

import asyncio
import re

import httpx
from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.core import prebooking_discovery_receipts
from app.logs.collection_audit import collection_event
from app.insurance import identity, prebooking_runtime, prebooking_transactions, stedi_discovery, stedi_payers


async def lookup(details: dict, provider_npi: str, api_key: str,
                 *, transport: httpx.AsyncBaseTransport | None = None, named_payer: str | None = None) -> dict:
    """Return one routable active policy; never choose between distinct policies."""
    inputs = {"patient": {"patient_first_name": details["given_name"],
                          "patient_last_name": details["family_name"],
                          "patient_birth_date": details["birth_date"]},
              "service_date": details["service_date"], "relationship": "unknown",
              "member_id": details.get("member_id") or ""}
    request = stedi_discovery.request_body(inputs, {"rendering_npi": provider_npi})
    if request is None:
        return {"status": "unavailable", "message": "Stedi discovery needs the patient name, birth date and clinic provider."}
    discovery_id = details.get('discovery_id')
    execution = prebooking_runtime.current.get()
    practice = execution.practice_id if execution else None
    key = prebooking_discovery_receipts.scope_key(practice, request) if practice and transport is None else None
    may_submit = True
    if key:
        try:
            may_submit, cached = await run_in_threadpool(prebooking_discovery_receipts.reserve, practice, key)
        except DatabaseError:
            return {'status': 'unavailable', 'message': 'The discovery receipt could not be reconciled.'}
        if discovery_id and cached and discovery_id != cached:
            return {'status': 'unavailable', 'message': 'This discovery receipt belongs to a different request.'}
        discovery_id = cached or discovery_id
    if discovery_id and not prebooking_discovery_receipts.valid_id(discovery_id):
        return {'status': 'unavailable', 'message': 'The discovery receipt could not be validated.'}
    async def fetch():
        async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=5), transport=transport) as client:
            response = (await client.get(stedi_discovery.URL + '/' + discovery_id, headers={'Authorization': api_key})
                        if discovery_id else await client.post(stedi_discovery.URL, headers={'Authorization': api_key}, json=request))
            response.raise_for_status()
            return response.json()

    async def withheld():
        # A previously reserved request without an ID may already have reached
        # Stedi. A same-job journal can still supply its definitive response;
        # never issue another POST from a different job to resolve uncertainty.
        return {'status': 'ERROR', 'submission_state': 'uncertain'}

    payload = await fetch() if discovery_id else await prebooking_transactions.recorded(
        'discovery', request, fetch if may_submit else withheld)
    if key and isinstance(payload, dict) and prebooking_discovery_receipts.valid_id(payload.get('discoveryId')):
        try:
            await run_in_threadpool(prebooking_discovery_receipts.remember, practice, key, payload['discoveryId'])
        except DatabaseError:
            # Retain the original journal if storage is temporarily unavailable.
            pass
    if not isinstance(payload, dict):
        raise ValueError("Invalid Stedi discovery response")
    discovery_id = payload.get("discoveryId") or discovery_id
    warning_codes = [row.get('code') for row in payload.get('warnings') or [] if isinstance(row, dict)
                     and re.fullmatch(r'[a-zA-Z0-9:_-]{1,100}', str(row.get('code') or ''))]
    if 'discovery::enrollment::not_enrolled' in warning_codes:
        collection_event('prebooking_recovery_attempt', stage='eligibility', source='insurance_discovery',
                         outcome='limited_enrollment', reason_code='discovery_enrollment_not_enrolled')
    if payload.get("status") == "PENDING":
        return {"status": "pending", "message": "Stedi is still searching for this patient's coverage.",
                "discovery_id": discovery_id if isinstance(discovery_id, str) else None}
    if payload.get("status") != "COMPLETE" or payload.get("errors"):
        return {"status": "unavailable", "message": "Stedi could not complete insurance discovery.",
                "discovery_id": discovery_id if isinstance(discovery_id, str) else None}
    items = payload.get("items")
    if not isinstance(items, list):
        raise ValueError("Invalid Stedi discovery items")
    candidates = stedi_discovery.candidates(payload, inputs, {})
    matching = [row for row in candidates if row["active_medical"]
                and row["identity_status"] == "MATCHED"
                and (not inputs["member_id"] or identity.normalized(row.get("member_id"))
                     == identity.normalized(inputs["member_id"]))]
    if named_payer:
        matching = [row for row in matching if identity.normalized(
            (stedi_discovery.parse_discovery_candidate(items[row["index"]]) or {}).get("payer"))
            == identity.normalized(named_payer)]
    policies = stedi_discovery.active_policy_count(matching, items, ["30"])
    if policies > 1:
        return {"status": "multiple", "message": "Stedi found more than one active policy for these demographics; no insurer was selected automatically."}
    if not matching:
        return {"status": "no_match", "message": (
            "Stedi found no insurance candidates from this name and birth date. Coverage may still exist; enter the insurer and member ID from the card for a direct check."
            if not items else
            "Stedi returned coverage candidates, but none matched this patient and birth date. Check the card details before a direct payer check.")}
    if policies != 1:
        return {"status": "unavailable", "message": "The Stedi result did not identify one complete active medical policy."}
    candidate = matching[0]
    item = items[candidate["index"]]
    parsed = stedi_discovery.parse_discovery_candidate(item) or {}
    payer_name = parsed.get("payer") or ""
    payer_identifier = parsed.get("payer_identifier") or ""
    if not parsed.get("member_id") or not payer_name or not payer_identifier:
        return {"status": "unavailable", "message": "Stedi found coverage but did not return a complete member ID and insurer route."}
    payer = await stedi_payers.search_payer(payer_name, [payer_identifier], api_key, transport=transport)
    if payer is None:
        options = await stedi_payers.payer_suggestions(payer_name, api_key, transport=transport)
        unsupported = [row for row in options if row["name"].casefold() == payer_name.casefold()
                       and row.get("eligibility_support") == "NOT_SUPPORTED"]
        if len(unsupported) == 1:
            payer = await stedi_payers.unsupported_payer(unsupported[0]["id"], api_key, transport=transport)
    if payer is None:
        return {"status": "unavailable", "message": "Stedi found coverage, but its insurer could not be mapped to one medical payer route."}
    subscriber = parsed.get("subscriber") or {}
    if parsed.get("relationship") == "dependent" and not all(
            subscriber.get(key) for key in ("firstName", "lastName")):
        return {"status": "unavailable", "message": "Stedi found dependent coverage but did not return the policyholder name."}
    return {"status": "matched", "message": "One active policy matched; ClinicForce will check its current visit benefits.",
            "discovery_id": discovery_id if isinstance(discovery_id, str) else None,
            "payer_id": payer["stediId"], "payer_name": payer["displayName"],
            "member_id": parsed["member_id"], "relationship": parsed["relationship"],
            "subscriber_given_name": subscriber.get("firstName"),
            "subscriber_family_name": subscriber.get("lastName"),
            "subscriber_birth_date": identity.birth_date(subscriber.get("dateOfBirth"))
                if subscriber.get("dateOfBirth") else None,
            "payer_eligibility_support": "NOT_SUPPORTED" if
                (payer.get("transactionSupport") or {}).get("eligibilityCheck") == "NOT_SUPPORTED" else None}


async def recover_policy(details: dict, npi: str, api_key: str, service_date: str,
                   payer: dict | None = None, *, replacement: bool = False,
                   named_payer: str | None = None, transport=None) -> tuple[dict, dict] | None:
    if not all(details.get(key) for key in ("given_name", "family_name", "birth_date")):
        return None
    inquiry = {**details, "service_date": service_date,
               "member_id": "" if replacement else details.get("member_id", "")}
    lookup_options = {}
    if named_payer:
        lookup_options.update(named_payer=named_payer, transport=transport)
    try:
        execution = prebooking_runtime.current.get()
        timeout = min(32, max(6, execution.seconds_left() - 10)) if execution else 32
        match = await asyncio.wait_for(lookup(inquiry, npi, api_key, **lookup_options), timeout)
        for _ in range(3):
            if match.get('status') != 'pending' or not match.get('discovery_id') or execution and execution.seconds_left() < 9:
                break
            match = await asyncio.wait_for(lookup({**inquiry, 'discovery_id': match['discovery_id']}, npi, api_key, **lookup_options), 6)
        if match.get("status") != "matched" or not match.get("member_id"):
            return None
        if (payer and payer.get("stediId") == match["payer_id"]
                and identity.normalized(details.get("member_id")) == identity.normalized(match["member_id"])
                and details.get("relationship") == match.get("relationship")
                and all(identity.normalized(details.get(field)) == identity.normalized(match.get(field))
                        for field in ("subscriber_given_name", "subscriber_family_name", "subscriber_birth_date")
                        if details.get("relationship") == "dependent")):
            return None
        routed = await stedi_payers.search_payer("", [match["payer_id"]], api_key, **({"transport": transport} if named_payer else {}))
        if not routed or routed.get("stediId") != match["payer_id"]:
            return None
    except (asyncio.TimeoutError, httpx.HTTPError, ValueError, TypeError, KeyError):
        return None
    return {**details, **{key: match.get(key) or "" for key in (
        "payer_id", "member_id", "subscriber_given_name", "subscriber_family_name")},
        "relationship": "dependent" if match.get("relationship") == "dependent" else "self",
        "subscriber_birth_date": match.get("subscriber_birth_date")}, routed
