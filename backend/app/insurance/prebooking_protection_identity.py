"""Recover inquiry identifiers from bound patient policies and retained 271s."""
import re

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from psycopg import Error as DatabaseError

from app.core import object_store, prebooking_identity_store
from app.insurance import (commercial, identity, prebooking, prebooking_271, prebooking_ecw,
                           prebooking_identity, prebooking_requirements, stedi_payers)

STATE_PAYER = {"stediId": "MHBFC", "primaryPayerId": "86916", "displayName": "Medicaid Texas - Acute",
               "aliases": ["617591011C21P", "617591011C21T"]}
_STATE_NAMES = {"texasmedicaid", "medicaidtexas", "medicaidtexasacute", "texasmedicaidacute", "medicaidoftexas", "tmhp",
                "texasmedicaidhealthcarepartnership", "texasmedicaidandhealthcarepartnership"}


def state_pcn(value: str | None) -> str | None:
    member = identity.normalized(value)
    return member if len(member) == 9 and member.isascii() and member.isdigit() else None


def state_payer(route: dict) -> bool:
    return (route.get("stediId") == STATE_PAYER["stediId"]
            and str(route.get("primaryPayerId")) == STATE_PAYER["primaryPayerId"])


def _same_patient(record: dict, details: dict) -> bool:
    return (record.get("relationship") == "self"
            and all(identity.normalized(record.get(key)) == identity.normalized(details.get(key))
                    and bool(details.get(key)) for key in ("given_name", "family_name"))
            and all(identity.normalized(record.get(key)) == identity.normalized(details.get(field))
                    for key, field in (("subscriber_given_name", "given_name"), ("subscriber_family_name", "family_name")))
            and (not record.get("subscriber_birth_date")
                 or identity.birth_date(record.get("subscriber_birth_date")) == details.get("birth_date")))


def chart_identifiers(registered: dict, details: dict, day: str) -> tuple[set[str], set[str]]:
    """Only a uniquely bound chart policy supplies another policy's identifier."""
    chart = (registered.get("source") or {}).get("_patient_id")
    if (not chart or not day or registered.get("service_date") != day
            or identity.normalized(registered.get("member_id")) != identity.normalized(details.get("member_id"))):
        return set(), set()
    mbi, pcn = set(), set()
    for row in [registered, *(registered.get("other_policies") or [])]:
        if (row.get("source") or {}).get("_patient_id") != chart or not _same_patient(row, details):
            continue
        member = str(row.get("member_id") or "")
        name = row.get("insurer_text") or ""
        if (prebooking_ecw.matches_payer(name, {"stediId": "CMS", "displayName": "Medicare"})
                and prebooking_requirements.mbi_format(member)):
            mbi.add(identity.normalized(member).upper())
        if identity.normalized(name) in _STATE_NAMES and (number := state_pcn(member)):
            pcn.add(number)
    return mbi, pcn


def retained_identifiers(practice: str, details: dict, payer: dict, registered: dict) -> tuple[set[str], set[str]]:
    """Read checksummed historical identifiers; never reuse historical benefits."""
    from app.insurance.prebooking_secondary import medicare_member_identifiers

    practices = prebooking_identity._scope(practice)
    member = identity.normalized(details.get("member_id"))
    dob = details.get("birth_date")
    if not member or not dob:
        return set(), set()
    chart = (registered.get("source") or {}).get("_patient_id")
    mbi, pcn = set(), set()
    try:
        same_policy = prebooking_identity_store.historical_responses(practices, member, dob)
        if len(same_policy) > prebooking_identity_store.MAX_CANDIDATES:
            return mbi, pcn
        other = prebooking_identity_store.historical_birth_responses(practices, dob) if chart else []
        if len(other) > prebooking_identity_store.MAX_CANDIDATES:
            other = []
        for row in same_policy:
            payload = _verified_payload(row)
            if payload and (npi := (payload.get("provider") or {}).get("npi")):
                payload = prebooking_271.recover_self_subscriber(prebooking_requirements.bind_route(payload, payer), details, npi)
            if (not payload or not prebooking_requirements.same_payer(payload, payer)
                    or not prebooking.matches_identity(payload, details)):
                continue
            mbi.update(medicare_member_identifiers(payload, details, require_public_program=False,
                                                    include_related_sources=False))
        for row in other:
            # A different historical member needs the same independently linked
            # chart AND the original submitted identity/provider/payer evidence.
            if row.get("chart") != chart or identity.birth_date(row.get("original_dob")) != dob:
                continue
            payload = _verified_payload(row)
            if not payload or not row.get("original_provider") or row["original_provider"] != (payload.get("provider") or {}).get("npi"):
                continue
            alternate = {**details, "member_id": row.get("original_member"), "relationship": "self"}
            original_payer = identity.normalized(row.get("original_payer"))
            if (not alternate["member_id"] or not original_payer or original_payer not in
                    {identity.normalized(payload.get("payerId")), *prebooking_requirements.bound_route_ids(payload)}
                    or any(row.get(field) and identity.normalized(row[field]) != identity.normalized(details.get(key))
                           for field, key in (("original_first", "given_name"), ("original_last", "family_name")))
                    or not prebooking.matches_identity(payload, alternate)):
                continue
            if stedi_payers.original_medicare_271(payload) and prebooking_requirements.mbi_format(alternate["member_id"]):
                mbi.add(identity.normalized(alternate["member_id"]).upper())
            if prebooking_requirements.same_payer(payload, STATE_PAYER) and (number := state_pcn(alternate["member_id"])):
                pcn.add(number)
    except (DatabaseError, BotoCoreError, ClientError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        # No partial historical result may arbitrarily select between conflicting IDs.
        return set(), set()
    return mbi, pcn


def _verified_payload(row: dict) -> dict | None:
    if not row.get("object_key") or not row.get("digest") or not object_store.owns_staff_document(
            row["object_key"], row["practice_id"], row["id"]):
        return None
    payload = object_store.verified_json(row["object_key"], row["digest"])
    if (not isinstance(payload, dict) or commercial.eligibility_errors(payload)
            or prebooking_271.rejection_rows(payload) or payload.get("dependent") or payload.get("dependents")):
        return None
    return payload


async def lookup_receipts(client, body: dict, route: dict, day: str) -> list[dict] | None:
    """Read the original no-SSN requests, which have no subscriber member ID to search on."""
    from app.insurance.prebooking_transaction_lookup import ROOT, _dated_scope
    from app.insurance.stedi_request_scope import same_request

    request = body["subscriber"]
    npi = body["provider"]["npi"]
    expected = {"payerId": route["stediId"],
                "provider": {"npi": npi, "name": {"organization": body["provider"]["organizationName"]}},
                "subscriber": {"dateOfBirth": request["dateOfBirth"], "address": request["address"],
                    "name": {"person": {key: request[key] for key in ("firstName", "lastName")}}},
                "encounter": {"dates": {"service": {"start": day}},
                              "services": [{"system": "STC", "value": "30"}]}}
    aliases = {key: route["stediId"] for key in prebooking_requirements.route_ids(route)}
    params, matches, seen = {"pageSize": 100}, [], set()
    async with httpx.AsyncClient(timeout=httpx.Timeout(4, connect=2), transport=client.transport,
                                 headers={"Authorization": client.settings.api_key}) as reader:
        for _ in range(20):
            page = await reader.get(ROOT, params=params)
            page.raise_for_status()
            data = page.json()
            if not isinstance(data.get("items"), list):
                return None
            for row in data["items"]:
                receipt = row.get("id") or ""
                if (row.get("isTest") or receipt in seen or not re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", receipt)
                        or (row.get("provider") or {}).get("npi") != npi
                        or not prebooking_requirements.route_contains(route, row.get("payerId"))
                        or identity.birth_date(row.get("subscriberDateOfBirth")) != identity.birth_date(request["dateOfBirth"])):
                    continue
                seen.add(receipt)
                original = await reader.get(f"{ROOT}/{receipt}/v4/request")
                original.raise_for_status()
                scoped = _dated_scope(original.json()["document"], day, submitted_at=row.get("submittedAt"))
                if not scoped or not same_request(scoped, expected, aliases):
                    continue
                response = await reader.get(f"{ROOT}/{receipt}/v4/response")
                response.raise_for_status()
                payload = response.json()["document"]
                if payload.get("id") not in (receipt, None):
                    return None
                matches.append({**payload, "id": receipt})
            token = data.get("nextPageToken")
            if not token:
                return matches
            if token == params.get("pageToken"):
                return None
            params["pageToken"] = token
    return None


async def manager_mbis(client, details: dict, payer: dict, context: dict) -> set[str] | None:
    """Search original same-policy Manager receipts for identifiers, not old benefits."""
    from app.insurance.prebooking_secondary import medicare_member_identifiers
    from app.insurance.prebooking_transaction_lookup import ROOT

    settings = getattr(client, "settings", None)
    allowed_providers = {context.get(key) for key in ("billing_npi", "rendering_npi")} - {None, ""}
    member = identity.normalized(details.get("member_id"))
    if not settings or not settings.api_key or not allowed_providers or not member:
        return None
    candidates, seen = [], set()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(4, connect=2), headers={"Authorization": settings.api_key},
                                     transport=client.transport) as reader:
            params = {"pageSize": 100}
            for _ in range(20):
                response = await reader.get(ROOT, params=params)
                response.raise_for_status()
                page = response.json()
                for row in page.get("items") or []:
                    receipt = row.get("id") or ""
                    if (row.get("isTest") or receipt in seen or not re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", receipt)
                            or (row.get("provider") or {}).get("npi") not in allowed_providers
                            or identity.normalized(row.get("subscriberMemberId")) != member):
                        continue
                    seen.add(receipt)
                    original = await reader.get(f"{ROOT}/{receipt}/v4/request")
                    original.raise_for_status()
                    body = original.json()["document"]
                    subscriber = body.get("subscriber") or {}
                    name = commercial.payer_person(subscriber)
                    if (not prebooking_requirements.route_contains(payer, body.get("payerId")) or body.get("dependent")
                            or identity.normalized(subscriber.get("memberId")) != member
                            or identity.birth_date(subscriber.get("dateOfBirth")) != details.get("birth_date")
                            or (body.get("provider") or {}).get("npi") != (row.get("provider") or {}).get("npi")
                            or any(name.get(field) and identity.normalized(name[field]) != identity.normalized(details.get(key))
                                   for field, key in (("firstName", "given_name"), ("lastName", "family_name")))):
                        continue
                    candidates.append((receipt, body))
                    if len(candidates) > 16:
                        return None
                token = page.get("nextPageToken")
                if not token:
                    break
                if token == params.get("pageToken"):
                    return None
                params["pageToken"] = token
            else:
                return None
            identifiers = set()
            for receipt, body in candidates:
                response = await reader.get(f"{ROOT}/{receipt}/v4/response")
                response.raise_for_status()
                payload = response.json()["document"]
                npi = body["provider"]["npi"]
                if (not prebooking_requirements.same_payer(payload, payer)
                        or (payload.get("provider") or {}).get("npi") != npi
                        or payload.get("id") not in (None, receipt) or commercial.eligibility_errors(payload)
                        or prebooking_271.rejection_rows(payload)):
                    continue
                payload = prebooking_271.recover_self_subscriber(prebooking_requirements.bind_route(payload, payer), details, npi)
                if prebooking.matches_identity(payload, details):
                    identifiers.update(medicare_member_identifiers(payload, details, require_public_program=False,
                                                                    include_related_sources=False))
            return identifiers
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        return None
