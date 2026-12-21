"""Recover beneficiary names from an independently bound alternate policy's MBI."""

from __future__ import annotations

from app.insurance import commercial, identity, prebooking, prebooking_271, prebooking_requirements, stedi_payers


def names_needed(details: dict) -> bool:
    return (prebooking_requirements.mbi_format(details.get("member_id"))
            and bool(details.get("birth_date")) and details.get("relationship") != "dependent"
            and not all(details.get(field) for field in ("given_name", "family_name")))


def candidate(payload: dict, details: dict) -> dict | None:
    """Project names only, never coverage, a prior receipt or a different policy."""
    from app.insurance import prebooking_secondary

    if (not names_needed(details) or not isinstance(payload, dict) or payload.get("_ecw_response")
            or not payload.get("payerId") or stedi_payers.original_medicare_271(payload)
            or payload.get("dependent") or payload.get("dependents") or commercial.eligibility_errors(payload)
            or prebooking_271.rejection_rows(payload)):
        return None
    subscriber = payload.get("subscriber") or {}
    old_member = subscriber.get("memberId")
    provider = (payload.get("provider") or {}).get("npi")
    if not old_member or not provider or identity.normalized(old_member) == identity.normalized(details["member_id"]):
        return None
    subject = {"member_id": old_member, "birth_date": details["birth_date"],
               "given_name": "", "family_name": "", "relationship": "self"}
    raw_providers = prebooking_271.raw_provider_npis(payload)
    if raw_providers and raw_providers != {provider}:
        return None
    payload = prebooking_271.recover_self_subscriber(payload, subject, provider)
    bound = prebooking.fill_payer_name(payload, subject)
    if not all(bound.get(field) for field in ("given_name", "family_name")) or not prebooking.matches_identity(payload, bound):
        return None
    # The documented identifier fields are identity evidence even if the payer
    # omitted a Medicare plan label. They cannot establish current entitlement.
    aliases = prebooking_secondary.medicare_member_identifiers(payload, bound, require_public_program=False)
    aliases |= prebooking_271.raw_medicare_aliases(payload, bound, provider)
    if {identity.normalized(value) for value in aliases} != {identity.normalized(details["member_id"])}:
        return None
    if any(details.get(field) and identity.normalized(details[field]) != identity.normalized(bound[field])
           for field in ("given_name", "family_name")):
        return None
    return {"given_name": bound["given_name"], "family_name": bound["family_name"], "relationship": "self"}


def retained_matches(practices: list[str], details: dict) -> list[dict]:
    """Read prior 271s with the exact DOB; trust only their verified raw identity."""
    from app.core import object_store, prebooking_identity_store as store
    from app.logs.collection_audit import collection_event

    rows = store.historical_birth_responses(practices, details["birth_date"])
    if len(rows) > store.MAX_CANDIDATES:
        raise RuntimeError("The alternate policy identity search reached its candidate limit.")
    matches = []
    for row in rows:
        if not object_store.owns_staff_document(row["object_key"], row["practice_id"], row["id"]):
            continue
        payload = object_store.verified_json(row["object_key"], row["digest"])
        if payload is None:
            raise RuntimeError("The retained alternate policy evidence could not be verified.")
        if found := candidate(payload, details):
            matches.append(found)
    collection_event("prebooking_recovery_attempt", stage="identity", source="medicare_alias_retained",
                     outcome="matched" if matches else "missing", count=len(matches))
    return matches


async def manager_candidate(reader, receipt: str, original: dict, details: dict, api_key: str) -> dict | None:
    """Bind a different policy's response to its retained original request."""
    from app.insurance.prebooking_transaction_lookup import ROOT

    subscriber = original.get("subscriber") or {}
    if (original.get("dependent") or not subscriber.get("memberId")
            or identity.birth_date(subscriber.get("dateOfBirth")) != details["birth_date"]
            or not original.get("payerId")):
        return None
    response = await reader.get(f"{ROOT}/{receipt}/v4/response")
    response.raise_for_status()
    payload = response.json()["document"]
    if (payload.get("id") not in (None, receipt)
            or (payload.get("provider") or {}).get("npi") != (original.get("provider") or {}).get("npi")
            or identity.normalized((payload.get("subscriber") or {}).get("memberId")) != identity.normalized(subscriber["memberId"])):
        return None
    if not identity.normalized(original["payerId"]) == identity.normalized(payload.get("payerId")):
        route = await stedi_payers.search_payer("", [original["payerId"]], api_key)
        if (not route or not prebooking_requirements.route_contains(route, original["payerId"])
                or not prebooking_requirements.route_contains(route, payload.get("payerId"))):
            return None
    found = candidate(payload, details)
    if not found:
        return None
    requested_name = commercial.payer_person(subscriber)
    if any(requested_name.get(key) and identity.normalized(requested_name[key]) != identity.normalized(found[field])
           for key, field in (("firstName", "given_name"), ("lastName", "family_name"))):
        return None
    return found


async def manager_matches(reader, rows: list[dict], details: dict, api_key: str, allowed_npis: set[str]) -> list[dict] | None:
    """Inspect bounded same-DOB/undated metadata against the original 270s."""
    from app.insurance.prebooking_transaction_lookup import ROOT
    from app.logs.collection_audit import collection_event

    if len(rows) > 40:
        collection_event("prebooking_recovery_attempt", stage="identity", source="medicare_alias_manager", outcome="limited")
        return None
    matches = []
    for row in rows:
        receipt = row["id"]
        response = await reader.get(f"{ROOT}/{receipt}/v4/request")
        response.raise_for_status()
        original = response.json()["document"]
        if (original.get("provider") or {}).get("npi") not in allowed_npis:
            continue
        member = (original.get("subscriber") or {}).get("memberId")
        if row.get("subscriberMemberId") and identity.normalized(member) != identity.normalized(row["subscriberMemberId"]):
            continue
        if found := await manager_candidate(reader, receipt, original, details, api_key):
            matches.append(found)
    collection_event("prebooking_recovery_attempt", stage="identity", source="medicare_alias_manager",
                     outcome="matched" if matches else "missing", count=len(matches))
    return matches
