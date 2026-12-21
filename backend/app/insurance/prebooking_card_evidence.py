"""Use the existing patient-bound card reader to correct a prospective subscriber."""
from __future__ import annotations

import asyncio

from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.insurance import identity, prebooking_ecw


async def recover(practice_id: str, details: dict, payer: dict, day: str) -> dict | None:
    if not details.get("member_id") or not details.get("birth_date"):
        return None
    try:
        patient = await run_in_threadpool(prebooking_ecw._linked_patient, practice_id,
            {**details, "given_name": "", "family_name": ""}, None, True)
        if not patient or not patient.get("id"):
            return None
        from app.api.routers.commercial_flow import commercial_previsit_card_hints
        card = await asyncio.wait_for(commercial_previsit_card_hints._read_card_hints(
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


def _stored_card_patients(practices: list[str], dob: str) -> list[dict]:
    """Select a short DOB shortlist of confirmed patients with saved or eCW cards."""
    from app.core import patient_store

    with patient_store._connection() as db:
        db.execute("SET LOCAL statement_timeout = '1500ms'")
        return db.execute("""SELECT p.id,p.practice_id,p.given_name,p.family_name,p.ecw_patient_id
            FROM staff_patients p WHERE p.practice_id=ANY(%s) AND p.birth_date=%s
              AND p.identity_status='confirmed' AND (
                p.ecw_patient_id IS NOT NULL OR EXISTS (
                  SELECT 1 FROM staff_intakes i WHERE i.practice_id=p.practice_id
                    AND (i.patient_id=p.id OR i.expected_patient_id=p.id)
                    AND jsonb_array_length(i.documents)>0))
            LIMIT 4""", (practices, dob)).fetchall()


async def recover_stored(practice_id: str, details: dict, payer: dict) -> tuple[dict | None, str]:
    from app.insurance.prebooking_identity import _scope

    candidates = await run_in_threadpool(_stored_card_patients, _scope(practice_id), details["birth_date"])
    if len(candidates) >= 4:
        return None, "card_candidate_limit"
    if not candidates:
        return None, "card_match_missing"
    from app.api.routers.commercial_flow import commercial_previsit_card_hints
    matches = []
    unavailable = False
    cards = await asyncio.gather(*(commercial_previsit_card_hints._read_card_hints(
        {"practice_id": patient["practice_id"], "patient_id": patient["id"]}, patient.get("ecw_patient_id"))
        for patient in candidates))
    for patient, card in zip(candidates, cards):
        fields = card.get("fields") or {}
        unavailable |= card.get("status") == "unavailable"
        if (card.get("status") != "read" or card.get("reference_only") or card.get("count") not in {1, 2}
                or not prebooking_ecw.matches_payer(fields.get("payer") or "", payer)
                or identity.normalized(fields.get("member_id")) != identity.normalized(details["member_id"])
                or (fields.get("birth_date") and identity.birth_date(fields["birth_date"]) != details["birth_date"])):
            continue
        printed = str(fields.get("member_name") or "")
        if "," in printed:
            family, given = printed.split(",", 1)
            printed = f"{given.strip()} {family.strip()}"
        if identity.normalized(printed) == identity.normalized(f"{patient['given_name']} {patient['family_name']}"):
            matches.append({"given_name": patient["given_name"], "family_name": patient["family_name"], "relationship": "self"})
    if len(matches) > 1:
        return None, "identity_conflict"
    if unavailable:
        return None, "card_source_unavailable"
    return (matches[0], "identity_verified") if matches else (None, "card_match_missing")


def cached_ecw_card_bytes(practice_id: str, chart_id: str) -> list[bytes]:
    """Read the same fresh private patient-card preview used by staff."""
    from botocore.exceptions import BotoCoreError, ClientError
    from app.core import ecw_card_refresh, object_store

    try:
        row = ecw_card_refresh.status(practice_id, chart_id)
        if not row or not ecw_card_refresh._fresh(row, ecw_card_refresh._now()):
            return []
        cards = row.get("cards") or []
        # Cache metadata does not retain dates of distinct source documents.
        # Do not pick an older card when a scan contains multiple card sets.
        if (not 1 <= len(cards) <= 2 or not all(item.get("id") and item.get("object_key") for item in cards)
                or len({item["id"].split(":", 1)[0] for item in cards}) != 1):
            return []
        contents = [object_store.get_object_bytes(item["object_key"]) for item in cards]
        return contents if all(isinstance(content, bytes) and len(content) <= 10_000_000 for content in contents) else []
    except (DatabaseError, BotoCoreError, ClientError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        return []
