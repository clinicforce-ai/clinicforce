"""Run an interactive pre-booking check through its durable background deadline."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os

from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from psycopg import Error as DatabaseError

from app.api.routers.staff_flow import prebooking_progress
from app.api.schemas.prebooking import PrebookingEstimateRequest
from app.core import prebooking_recovery_store as store
from app.insurance import prebooking_bootstrap, prebooking_unavailable
from app.logs.collection_audit import collection_event, request_id

INTERACTIVE_SECONDS = 20
_tasks: set[asyncio.Task] = set()


def enabled() -> bool:
    return bool(os.getenv("ECS_CONTAINER_METADATA_URI_V4"))


async def fallback(value: PrebookingEstimateRequest, actor: dict, *, pending: str | None = None) -> dict:
    day = value.service_date.isoformat() if value.service_date else prebooking_bootstrap.today()
    message = ("ClinicForce is continuing this estimate in the background." if pending else
               "Review any existing payer transaction before retrying this check.")
    reason = "recovery_in_progress" if pending else "uncertain_submission"
    result = await run_in_threadpool(prebooking_unavailable.result, actor["practice_id"],
        {**value.model_dump(mode="json"), "collection_blocker": message, "offer_patient_card": False},
        {"stediId": value.payer_id, "displayName": value.insurer_text or value.payer_id or "No insurer entered"},
        day, [row.model_dump() for row in value.selected_services], message, None, False, reason)
    if pending:
        result["recovery_job_id"] = pending
        result["recovery_pending"] = True
        result["collection"]["basis"] = "recovery_in_progress"
    return result


async def _execute(job: dict, *, reclaimed: bool = False) -> JSONResponse:
    from app.api.routers.staff_flow.staff_prebooking import execute_prebooking

    actor = job["actor"]
    trace = request_id.set(actor.get("audit_request_id") or request_id.get())
    value = PrebookingEstimateRequest.model_validate(job["inputs"])
    try:
        verified_actor = await run_in_threadpool(store.authorized_actor, actor) if reclaimed else actor
        if not verified_actor or job["attempts"] > 4:
            body = await fallback(value, actor)
        else:
            if verified_actor.get("role") != "admin" and value.billing_protection:
                value = value.model_copy(update={"billing_protection": None})
            result = await execute_prebooking(value, {**verified_actor, "_recovery_attempt": job["attempts"],
                "_recovery_checkpoint": job.get("checkpoint") or {}}, job_id=job["id"])
            body = json.loads(result.body)
    except Exception:
        collection_event("prebooking_job_stopped", stage="prebooking", reason_code="source_failure")
        body = await fallback(value, actor)
    finally:
        request_id.reset(trace)
    answer_scope = body.pop("_payer_answer_scope", None)
    if actor.get("patient_self_service"):
        body["clinic_name"] = actor["practice_name"]
    continuable = body.pop("_recovery_continuable", False) or (body.get("benefit_review") or {}).get("stop_reason") in {
        "request_deadline", "tool_budget_exhausted"}
    if continuable and job["attempts"] < 4:
        pending = {**body, "recovery_job_id": job["id"], "recovery_pending": True}
        if await run_in_threadpool(store.defer, job, pending):
            deferred_trace = request_id.set(actor.get("audit_request_id") or request_id.get())
            try:
                collection_event("prebooking_job_deferred", stage="prebooking", reason_code="recovery_continues")
            finally:
                request_id.reset(deferred_trace)
            return JSONResponse(pending, headers={"Cache-Control": "no-store"})
    scheduling = body.get("medicare_scheduling") or {}
    ma = scheduling.get("medicare_advantage")
    msp = scheduling.get("medicare_secondary") or {}
    if (not actor.get("patient_self_service") and scheduling.get("status") == "verification_required"
            and (body.get("coverage") or {}).get("status") == "active_today"
            and msp.get("primary_network_status") != "out_of_network" and (not ma or ma.get("can_confirm"))):
        scheduling["confirmation_token"] = job["id"]
    if answer_scope and body.get("payer_call") and not actor.get("patient_self_service"):
        fields = answer_scope["fields"]
        body["payer_answer_verification"] = {"verification_token": job["id"],
            "deductible": "deductible_remaining_cents" in fields, "out_of_pocket": "oop_remaining_cents" in fields,
            "deductible_applies": "deductible_applies" in fields, "copay": "copay_cents" in fields,
            "coinsurance": "coinsurance_basis_points" in fields,
            "cost_share_sequence": bool(answer_scope.get("sequence_allowed"))}
        job = {**job, "payer_answer_scope": answer_scope}
    await run_in_threadpool(store.finish, job, body)
    if link_id := actor.get("prebooking_resume_link"):
        from app.core import prebooking_card_resume_store
        await run_in_threadpool(prebooking_card_resume_store.finish,
            {"id": link_id, "practice_id": actor["practice_id"]}, "checking", "complete", body)
    body.pop("clinic_name", None)
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


async def start(value: PrebookingEstimateRequest, actor: dict) -> JSONResponse:
    # Freeze the original implicit service date and keep the patient/clinic authorization.
    inputs = value.model_dump(mode="json")
    inputs["service_date"] = inputs["service_date"] or prebooking_bootstrap.today()
    fingerprint = hashlib.sha256(json.dumps(
        [inputs, actor.get("prebooking_verified_card"), actor.get("prebooking_resume_link")],
        sort_keys=True).encode()).hexdigest()
    try:
        job, created = await run_in_threadpool(store.reserve, inputs, {**actor, "audit_request_id": request_id.get()}, fingerprint)
    except (DatabaseError, RuntimeError):
        body = await fallback(value, actor)
        body["collection"]["reason"] = "Collect $0 upfront. ClinicForce could not safely persist eligibility recovery."
        return JSONResponse(body, headers={"Cache-Control": "no-store"})
    if created:
        async def run():
            return await prebooking_progress.join(("durable", job["id"]), lambda: _execute(job))

        task = asyncio.create_task(run())
        _tasks.add(task)
        task.add_done_callback(_finished)
        try:
            limit = 150 if actor.get("prebooking_verified_card") else INTERACTIVE_SECONDS
            return await asyncio.wait_for(asyncio.shield(task), limit)
        except (asyncio.TimeoutError, DatabaseError):
            pass
    return JSONResponse(await fallback(value, actor, pending=job["id"]), headers={"Cache-Control": "no-store"})


def _finished(task: asyncio.Task) -> None:
    _tasks.discard(task)
    if not task.cancelled():
        task.exception()  # A failed write leaves the durable lease available for recovery.


async def resume_loop() -> None:
    await asyncio.sleep(20)
    ticks = 0
    rate_worker = None
    while True:
        try:
            if ticks % 120 == 0:
                await run_in_threadpool(store.expire)
            if rate_worker is None or rate_worker.done():
                from app.core import prebooking_public_rate_store as rate_store
                from app.insurance import prebooking_public_rates
                async def run_rate(job):
                    result = await run_in_threadpool(prebooking_public_rates.scan, job["query"])
                    await run_in_threadpool(rate_store.finish, job, result)
                    collection_event("prebooking_public_rate_research", stage="financial_evidence", source="public_rate_file",
                                     outcome=result.get("status"), count=len(result.get("rates") or result.get("ranges") or {}))
                try:
                    rate_job = await run_in_threadpool(rate_store.claim)
                except DatabaseError:
                    rate_job = None
                    collection_event("prebooking_job_stopped", stage="prebooking", reason_code="public_rate_queue_unavailable")
                if rate_job:
                    rate_worker = asyncio.create_task(run_rate(rate_job))
                    _tasks.add(rate_worker)
                    rate_worker.add_done_callback(_finished)
            if job := await run_in_threadpool(store.claim):
                await _execute(job, reclaimed=True)
        except Exception:
            collection_event("prebooking_job_stopped", stage="prebooking", reason_code="queue_unavailable")
        ticks += 1
        await asyncio.sleep(15)
