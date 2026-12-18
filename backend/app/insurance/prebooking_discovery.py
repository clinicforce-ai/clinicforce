"""One unsaved Stedi demographic discovery, with exact patient and policy checks."""

from __future__ import annotations

import httpx

from app.insurance import identity, prebooking_transactions, stedi_discovery, stedi_payers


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
    url = stedi_discovery.URL
    if details.get("discovery_id"):
        url += "/" + details["discovery_id"]
    async def fetch():
        async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=5), transport=transport) as client:
            response = (await client.get(url, headers={"Authorization": api_key})
                        if details.get("discovery_id") else
                        await client.post(url, headers={"Authorization": api_key}, json=request))
            response.raise_for_status()
            return response.json()

    payload = await fetch() if details.get("discovery_id") else await prebooking_transactions.recorded(
        "discovery", request, fetch)
    if not isinstance(payload, dict):
        raise ValueError("Invalid Stedi discovery response")
    discovery_id = payload.get("discoveryId") or details.get("discovery_id")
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
