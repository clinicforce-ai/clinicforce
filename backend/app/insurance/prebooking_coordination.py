"""Read Stedi's plan-order result when a bound 271 identifies other coverage."""
from __future__ import annotations

import httpx

from app.insurance import commercial, identity, prebooking, prebooking_transactions, stedi_cob


def _identity(payload: dict, details: dict, payer: dict) -> dict:
    dependent = bool(payload.get("dependent"))
    subscriber = commercial.payer_person(payload.get("subscriber") or {})
    return identity.compare(payload, {"patient_first": details["given_name"], "patient_last": details["family_name"],
        "patient_birth_date": details["birth_date"], "member_id": details["member_id"],
        "subscriber_first": subscriber.get("firstName"), "subscriber_last": subscriber.get("lastName"),
        "relationship": "" if dependent else "self", "payer_id": payer["stediId"]})


async def check(client, payload: dict, details: dict, payer: dict, context: dict, day: str) -> dict | None:
    if not prebooking.matches_identity(payload, details):
        return None
    body, _, _ = stedi_cob.prepare_request(payer, context, payload,
        {**commercial.normalize_stedi_271(payload, "30", False, service_date=day),
         "identity": _identity(payload, details, payer)}, day)
    settings = getattr(client, "settings", None)
    if not body or not settings or not settings.api_key:
        return None
    try:
        async def submit():
            async with httpx.AsyncClient(timeout=httpx.Timeout(6, connect=2), transport=client.transport) as transport:
                response = await transport.post(stedi_cob.URL, headers={"Authorization": settings.api_key}, json=body)
                return {} if response.is_error else response.json()

        payload = await prebooking_transactions.recorded("coordination", body, submit)
        if not payload or payload.get("outcome") == "unavailable":
            return None
        result = stedi_cob.response_summary(payload)
    except (httpx.HTTPError, ValueError, TypeError):
        return None
    # A lack of overlap in Stedi's supported network cannot negate the
    # specifically reported secondary policy or replace its member benefits.
    return {"status": result["status"], "primacy_determined": result["primacy_determined"],
            "payer_roles": result["payer_roles"]}
