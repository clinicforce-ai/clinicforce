"""Resume the original staff estimate from one scoped secure card receipt."""

from __future__ import annotations

import asyncio
import json
from hashlib import sha256
from urllib.parse import quote
from uuid import uuid4

from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.api.schemas.prebooking import PrebookingEstimateRequest
from app.api.settings import PUBLIC_BASE_URL
from app.core import clinic_store, intake_links_store, object_store, patient_store, prebooking_card_resume_store as store, staff_store
from psycopg.types.json import Jsonb
from app.insurance import identity, patient_card_extraction, prebooking_requirements, stedi_payers, v1_sources
from app.insurance.ecw.ecw_card_packets import inspect_card_in_worker
from app.logs import collection_audit

SCAN_SECONDS = 15


def begin(actor: dict, clinic: dict, value: PrebookingEstimateRequest, payer: dict,
          required_names: list[str] | None = None) -> dict:
    intake_links_store.check_rate(actor["id"], actor["practice_id"], "staff-prebooking-card")
    request = value.model_dump(mode="json")
    request.pop("planning_resume_job_id", None)  # The secure card link has its own continuation scope.
    request["payer_id"] = payer["stediId"]
    if payer.get("stediId") and payer.get("displayName"):
        request["insurer_text"] = payer["displayName"]
    request["member_id"] = prebooking_requirements.normalize_member(request, payer)["member_id"]
    row, code = intake_links_store.create_link(clinic, actor, prebooking_request=request, prebooking_required_names=required_names)
    return {"link_id": row["id"], "url": f"{PUBLIC_BASE_URL.rstrip('/')}/{quote(row['clinic_code'])}/{code}"}


async def attach(answer: dict, actor: dict, clinic: dict | None, value: PrebookingEstimateRequest,
                 payer: dict, details: dict) -> dict:
    """Attach an owner-bound patient continuation to an exhausted identity case."""
    if (not answer.get("offer_patient_card") or not clinic or actor.get("patient_self_service")
            or actor.get("prebooking_verified_card") or actor.get("prebooking_resume_link")
            or not details.get("patient_card_clinic_npi") or not actor.get("id")):
        return answer
    answer["patient_card_clinic_npi"] = details["patient_card_clinic_npi"]
    fields = ("member_id", "given_name", "family_name", "relationship", "subscriber_given_name",
              "subscriber_family_name", "subscriber_birth_date")
    corrected = value.model_copy(update={key: details[key] for key in fields if details.get(key)})
    try:
        answer["card_recovery"] = await run_in_threadpool(begin, actor, clinic, corrected, payer, answer.get("required_patient_identity_fields"))
    except (DatabaseError, intake_links_store.UploadLinkError, KeyError, ValueError, RuntimeError):
        collection_audit.collection_event("prebooking_card_resume", stage="link_creation", outcome="source_unavailable")
        from app.insurance import prebooking_runtime
        if (execution := prebooking_runtime.current.get()) and execution.job_id:
            answer["_card_link_retry_context"] = {"request": corrected.model_dump(mode="json"),
                "payer": {key: payer[key] for key in ("stediId", "displayName", "primaryPayerId") if key in payer}}
    return answer



def retry_link(job_id: str, actor: dict) -> dict:
    """Recreate a missing secure link from an owner-scoped terminal job, without a payer check."""
    with patient_store._connection() as db:
        row = db.execute("""SELECT result,checkpoint FROM prebooking_recovery_jobs
            WHERE id=%s AND owner_id=%s AND practice_id=%s AND portal=false
              AND state='complete' AND expires_at>now() FOR UPDATE""",
            (job_id, actor["id"], actor["practice_id"])).fetchone()
        if not row or not row.get("result"):
            raise intake_links_store.UploadLinkError("Estimate continuation not found.", 404)
        result, checkpoint = row["result"], row.get("checkpoint") or {}
        if result.get("card_recovery"):
            return result["card_recovery"]
        pending = checkpoint.get("card_link_retry_context")
        if not pending or result.get("card_link_retry_token") != job_id:
            raise intake_links_store.UploadLinkError("No patient information link is awaiting retry.", 404)
        clinic = clinic_store.get_for_practice(actor["practice_id"], actor["practice_name"])
        if not clinic:
            raise intake_links_store.UploadLinkError("The clinic's patient link is unavailable.", 503)
        value = PrebookingEstimateRequest.model_validate(pending["request"])
        if actor.get("role") != "admin" and value.billing_protection:
            value = value.model_copy(update={"billing_protection": None})
        link = begin(actor, clinic, value, pending["payer"], result.get("required_patient_identity_fields"))
        result["card_recovery"] = link
        result.pop("card_link_retry_token", None)
        checkpoint.pop("card_link_retry_context", None)
        db.execute("UPDATE prebooking_recovery_jobs SET result=%s,checkpoint=%s WHERE id=%s",
                   (Jsonb(result), Jsonb(checkpoint), job_id))
        return link


def _verify_card(card: dict, submitted: dict, request: dict) -> dict | None:
    dob = request["birth_date"]
    given, family = submitted.get("given_name"), submitted.get("family_name")
    printed_member = str(card.get("member_id") or "").strip()
    printed_payer = str(card.get("payer") or "").strip()
    if (not given or not family or not printed_member or not printed_payer
            or identity.birth_date(submitted.get("birth_date")) != dob
            or any(request.get(key) and identity.normalized(request[key]) != identity.normalized(submitted[key])
                   for key in ("given_name", "family_name"))):
        return None
    names = str(card.get("member_name") or "").strip()
    if "," in names:
        last, first = names.split(",", 1)
        names = f"{first.strip()} {last.strip()}"
    medicare = stedi_payers.original_medicare_route({"stediId": request.get("payer_id")})
    relationship = submitted.get("relationship") or request.get("relationship") or "self"
    subscriber = {key: submitted.get(key) or request.get(key) for key in
                  ("subscriber_given_name", "subscriber_family_name", "subscriber_birth_date")}
    if relationship == "dependent":
        if medicare or not (subscriber["subscriber_given_name"] and subscriber["subscriber_family_name"]):
            return None
        expected = f"{subscriber['subscriber_given_name']} {subscriber['subscriber_family_name']}"
    else:
        expected = f"{given} {family}"
    card_dob = identity.birth_date(card.get("birth_date")) if card.get("birth_date") else None
    if card_dob and card_dob != dob and (relationship != "dependent" or card_dob != subscriber["subscriber_birth_date"]):
        return None
    if identity.normalized(names) != identity.normalized(expected):
        return None
    same_member = identity.normalized(printed_member) == identity.normalized(request.get("member_id"))
    entered_member = identity.normalized(submitted.get("member_id"))
    if medicare:
        if printed_payer != "Medicare" or (entered_member and entered_member != identity.normalized(printed_member)):
            return None
        if same_member:
            return {"given_name": given, "family_name": family, "relationship": "self"}
        if not entered_member or not prebooking_requirements._MBI.fullmatch(printed_member.upper()):
            return None
        return {"given_name": given, "family_name": family, "relationship": "self",
                "member_id": printed_member.upper(), "payer_id": request["payer_id"], "insurer_text": "Medicare"}
    if (entered_member and entered_member != identity.normalized(printed_member)) or (not same_member and not entered_member):
        return None
    same_payer = identity.normalized(printed_payer) == identity.normalized(request.get("insurer_text"))
    # A newly read card may materially correct the member, payer or missing
    # identity fields. It cannot authorize a repeat of an unchanged inquiry.
    if (same_member and same_payer and request.get("given_name") and request.get("family_name")
            and relationship == request.get("relationship") and (relationship == "self" or
            all(subscriber[key] == request.get(key) for key in subscriber))):
        return None
    return {"given_name": given, "family_name": family, "relationship": relationship,
            "member_id": printed_member, "insurer_text": printed_payer,
            "payer_id": request.get("payer_id", "") if same_payer else "", "payer_eligibility_support": None,
            **({key: value for key, value in subscriber.items() if value} if relationship == "dependent" else {})}



def _patient_details(submitted: dict, request: dict) -> dict | None:
    """Accept an explicit patient correction; the payer still establishes identity."""
    given, family = submitted.get("given_name"), submitted.get("family_name")
    if (not given or not family or identity.birth_date(submitted.get("birth_date")) != request["birth_date"]
            or any(request.get(key) and identity.normalized(request[key]) != identity.normalized(submitted[key])
                   for key in ("given_name", "family_name"))):
        return None
    member = submitted.get("member_id") or request.get("member_id") or ""
    insurer = submitted.get("insurer") or request.get("insurer_text") or ""
    same_payer = identity.normalized(insurer) == identity.normalized(request.get("insurer_text"))
    if stedi_payers.original_medicare_route({"stediId": request.get("payer_id")}) and (
            not same_payer or identity.normalized(member) != identity.normalized(request.get("member_id"))):
        return None
    relationship = submitted.get("relationship") or request.get("relationship") or "self"
    subscriber = {key: submitted.get(key) or request.get(key) for key in
                  ("subscriber_given_name", "subscriber_family_name", "subscriber_birth_date")}
    if relationship == "dependent" and not (subscriber["subscriber_given_name"] and subscriber["subscriber_family_name"]):
        return None
    correction = {"given_name": given, "family_name": family, "member_id": member, "insurer_text": insurer,
                  "payer_id": request.get("payer_id", "") if same_payer else "", "relationship": relationship,
                  **({key: value for key, value in subscriber.items() if value} if relationship == "dependent" else {})}
    if all(identity.normalized(str(value or "")) == identity.normalized(str(request.get(key) or ""))
           for key, value in correction.items()):
        return None
    return {**correction, "payer_eligibility_support": None, "_patient_provided_only": True}


def _card(row: dict, request: dict) -> dict | None:
    intake = staff_store.get_intake(row["intake_id"], row["practice_id"])
    if not intake or intake["upload_link_id"] != row["id"] or intake["source"] != "patient_upload":
        return None
    documents = intake["documents"]
    if not documents:
        return _patient_details(intake["fields"], request)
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
    try:
        fields, _ = v1_sources.card_fields(patient_card_extraction._pages(contents))
    except (ValueError, RuntimeError, TimeoutError):
        collection_audit.collection_event("prebooking_card_resume", stage="card_ocr", outcome="patient_details_fallback")
        return _patient_details(intake["fields"], request)
    if not any(fields.get(key) for key in ("member_id", "member_name", "payer", "birth_date")):
        return _patient_details(intake["fields"], request)
    return _verify_card(fields, intake["fields"], request)


async def resume(row: dict) -> None:
    from app.api.services import prebooking_jobs
    from app.insurance.prebooking_bootstrap import today

    job = row["prebooking_resume"]
    if job.get("input_source") == "staff_names":
        await resume_staff_names(row)
        return
    request = job["request"]
    durable = prebooking_jobs.enabled()
    if durable and not await run_in_threadpool(store.claim, row, durable=True):
        return
    expected = "checking" if durable else "awaiting_card"
    if request.get("service_date") and request["service_date"] < today():
        await run_in_threadpool(store.finish, row, expected, "visit_date_passed")
        return
    try:
        card = await asyncio.wait_for(inspect_card_in_worker(_card, row, request), 78)
    except Exception:
        collection_audit.collection_event("prebooking_card_resume", stage="card_ocr", outcome="source_unavailable")
        if not durable:
            await run_in_threadpool(store.finish, row, expected, "card_unavailable")
        return
    if not card:
        await run_in_threadpool(store.finish, row, expected, "card_unverified")
        return
    if not durable and not await run_in_threadpool(store.claim, row):
        return
    await _execute_claimed(row, request, card, durable)


async def resume_staff_names(row: dict, already_claimed: bool = False) -> None:
    """Start or reclaim the same estimate after an authenticated name answer."""
    from app.api.services import prebooking_jobs
    from app.insurance.prebooking_bootstrap import today

    durable = prebooking_jobs.enabled()
    if not already_claimed and (not durable or not await run_in_threadpool(store.claim, row, durable=True)):
        return
    request = row["prebooking_resume"]["request"]
    if request.get("service_date") and request["service_date"] < today():
        await run_in_threadpool(store.finish, row, "checking", "visit_date_passed")
        return
    await _execute_claimed(row, request, {"_patient_provided_only": True}, durable)


async def _execute_claimed(row: dict, request: dict, card: dict, durable: bool) -> None:
    from app.api.routers.staff_flow.staff_prebooking import estimate_prebooking

    job = row["prebooking_resume"]
    claim_token = row["prebooking_resume"].get("claim_token") if durable else None
    token = collection_audit.request_id.set(str(uuid4()))
    try:
        actor = {"id": row["staff_id"], "practice_id": row["practice_id"], "practice_name": row["practice_name"],
                 "role": row["role"], "origin_ip_chain": job.get("origin_ip_chain"), "prebooking_resume_link": row["id"]}
        if claim_token:
            actor["prebooking_resume_claim"] = claim_token
        supplied_only = card.pop("_patient_provided_only", False)
        if not supplied_only:
            actor["prebooking_verified_card"] = card
        if "member_id" in card:
            request = {**request, **card}
        if actor["role"] != "admin" and request.get("billing_protection"):
            request = {**request, "billing_protection": None}
        answer = await estimate_prebooking(PrebookingEstimateRequest.model_validate(request), actor)
        result = json.loads(answer.body)
        if not durable and not result.get("recovery_pending"):
            await run_in_threadpool(store.finish, row, "checking", "complete", result)
        collection_audit.collection_event("prebooking_card_resume", stage="eligibility", outcome="complete")
    except Exception:
        if not durable:
            await run_in_threadpool(store.finish, row, "checking", "review_submission")
        collection_audit.collection_event("prebooking_card_resume", stage="eligibility", outcome="resume_pending" if durable else "review_submission")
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
            from app.api.services import prebooking_jobs
            for receipt in await run_in_threadpool(store.ready, allow_reclaim=prebooking_jobs.enabled()):
                await resume(receipt)
        except Exception:
            collection_audit.collection_event("prebooking_card_resume", stage="queue", outcome="source_unavailable")
        ticks += 1
        await asyncio.sleep(SCAN_SECONDS)
