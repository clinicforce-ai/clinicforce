"""Use the existing patient-bound card reader to correct a prospective subscriber."""
from __future__ import annotations

import asyncio

from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.insurance import identity, prebooking_ecw


async def recover(practice_id: str, details: dict, payer: dict, day: str) -> dict | None:
    from app.api.routers.commercial_flow.commercial_previsit_card_hints import _read_card_hints

    if not details.get("member_id") or not details.get("birth_date"):
        return None
    try:
        patient = await run_in_threadpool(prebooking_ecw._linked_patient, practice_id,
            {**details, "given_name": "", "family_name": ""}, None, True)
        if not patient or not patient.get("id"):
            return None
        card = await asyncio.wait_for(_read_card_hints(
            {"practice_id": practice_id, "patient_id": patient["id"]}, patient.get("ecw_patient_id")), 6)
    except (TimeoutError, asyncio.TimeoutError, ValueError, TypeError, KeyError, RuntimeError, DatabaseError):
        return None
    fields = (card or {}).get("fields") or {}
    first, last = patient.get("given_name"), patient.get("family_name")
    member = identity.normalized(details["member_id"])
    if (not card or card.get("reference_only") or card.get("count") not in {1, 2} or not first or not last
            or not prebooking_ecw.matches_payer(fields.get("payer") or "", payer)
            or identity.normalized(fields.get("member_id")) != member
            or identity.normalized(fields.get("member_name")) != identity.normalized(f"{first} {last}")
            or fields.get("birth_date") and identity.birth_date(fields["birth_date"]) != details["birth_date"]):
        return None
    candidate = {**details, "given_name": first, "family_name": last}
    policy = await prebooking_ecw.corroborate(practice_id, candidate, payer, day)
    if not policy or not policy.get("member_id"):
        if identity.birth_date(patient.get("birth_date")) == details["birth_date"] and details.get("relationship") != "dependent":
            return {"given_name": first, "family_name": last}
        return None
    return {key: policy[key] for key in ("given_name", "family_name", "relationship", "subscriber_given_name",
                                        "subscriber_family_name", "subscriber_birth_date") if key in policy}
