"""Resume the original staff estimate from one scoped secure card receipt."""

from __future__ import annotations

import asyncio
import json
from hashlib import sha256
from urllib.parse import quote
from uuid import uuid4

from fastapi.concurrency import run_in_threadpool

from app.api.schemas.prebooking import PrebookingEstimateRequest
from app.api.settings import PUBLIC_BASE_URL
from app.core import intake_links_store, object_store, prebooking_card_resume_store as store, staff_store
from app.insurance import identity, patient_card_extraction, prebooking_requirements, v1_sources
from app.logs import collection_audit

SCAN_SECONDS = 15


def begin(actor: dict, clinic: dict, value: PrebookingEstimateRequest, payer: dict) -> dict:
    intake_links_store.check_rate(actor["id"], actor["practice_id"], "staff-prebooking-card")
    request = value.model_dump(mode="json")
    request["payer_id"] = payer["stediId"]
    request["member_id"] = prebooking_requirements.normalize_member(request, payer)["member_id"]
    row, code = intake_links_store.create_link(clinic, actor, prebooking_request=request)
    return {"link_id": row["id"], "url": f"{PUBLIC_BASE_URL.rstrip('/')}/{quote(row['clinic_code'])}/{code}"}


def _verify_card(card: dict, submitted: dict, request: dict) -> dict | None:
    dob = request["birth_date"]
    given, family = submitted.get("given_name"), submitted.get("family_name")
    if (not given or not family or identity.birth_date(submitted.get("birth_date")) != dob
            or (card.get("birth_date") and identity.birth_date(card["birth_date"]) != dob)
            or identity.normalized(card.get("member_id")) != identity.normalized(request["member_id"])
            or card.get("payer") != "Medicare"):
        return None
    names = str(card.get("member_name") or "").strip()
    if "," in names:
        last, first = names.split(",", 1)
        names = f"{first.strip()} {last.strip()}"
    if identity.normalized(names) != identity.normalized(f"{given} {family}"):
        return None
    return {"given_name": given, "family_name": family, "relationship": "self"}


def _card(row: dict, request: dict) -> dict | None:
    intake = staff_store.get_intake(row["intake_id"], row["practice_id"])
    if not intake or intake["upload_link_id"] != row["id"] or intake["source"] != "patient_upload":
        return None
    documents = intake["documents"]
    if not 1 <= len(documents) <= 2:
        return None
    contents = []
    for document in documents:
        key = document["object_key"]
        if not object_store.owns_staff_document(key, row["practice_id"], intake["id"]):
            return None
        data = object_store.get_object_bytes(key)
        if sha256(data).hexdigest() != document.get("sha256"):
            return None
        contents.append(data)
    fields, _ = v1_sources.card_fields(patient_card_extraction._pages(contents))
    return _verify_card(fields, intake["fields"], request)


async def resume(row: dict) -> None:
    from app.api.routers.staff_flow.staff_prebooking import estimate_prebooking
    from app.insurance.prebooking_bootstrap import today

    job = row["prebooking_resume"]
    request = job["request"]
    if request.get("service_date") and request["service_date"] < today():
        await run_in_threadpool(store.finish, row, "awaiting_card", "visit_date_passed")
        return
    try:
        card = await asyncio.wait_for(run_in_threadpool(_card, row, request), 30)
    except Exception:
        collection_audit.collection_event("prebooking_card_resume", stage="card_ocr", outcome="source_unavailable")
        await run_in_threadpool(store.finish, row, "awaiting_card", "card_unavailable")
        return
    if not card:
        await run_in_threadpool(store.finish, row, "awaiting_card", "card_unverified")
        return
    # Persist the paid-inquiry gate before the normal execution. A process
    # failure after this transition may have transmitted the 270.
    if not await run_in_threadpool(store.claim, row):
        return
    token = collection_audit.request_id.set(str(uuid4()))
    try:
        actor = {"id": row["staff_id"], "practice_id": row["practice_id"], "practice_name": row["practice_name"],
                 "role": row["role"], "origin_ip_chain": job.get("origin_ip_chain"), "prebooking_verified_card": card,
                 "prebooking_resume_link": row["id"]}
        if actor["role"] != "admin" and request.get("billing_protection"):
            request = {**request, "billing_protection": None}
        answer = await estimate_prebooking(PrebookingEstimateRequest.model_validate(request), actor)
        result = json.loads(answer.body)
        if not result.get("recovery_pending"):
            await run_in_threadpool(store.finish, row, "checking", "complete", result)
        collection_audit.collection_event("prebooking_card_resume", stage="eligibility", outcome="complete")
    except Exception:
        await run_in_threadpool(store.finish, row, "checking", "review_submission")
        collection_audit.collection_event("prebooking_card_resume", stage="eligibility", outcome="review_submission")
    finally:
        collection_audit.request_id.reset(token)


async def resume_local_upload(link_id: str) -> None:
    """Handle the committed receipt in a standalone server without the ECS worker."""
    for receipt in await run_in_threadpool(store.ready, link_id):
        await resume(receipt)


async def run_loop() -> None:
    await asyncio.sleep(SCAN_SECONDS)
    ticks = 0
    while True:
        try:
            if ticks % 240 == 0:
                await run_in_threadpool(store.expire)
            for receipt in await run_in_threadpool(store.ready):
                await resume(receipt)
        except Exception:
            collection_audit.collection_event("prebooking_card_resume", stage="queue", outcome="source_unavailable")
        ticks += 1
        await asyncio.sleep(SCAN_SECONDS)
