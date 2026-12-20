"""Preserve definitive Stedi replies across restarts of a pre-booking recovery."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import httpx

from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.core import prebooking_recovery_store as store
from app.insurance import prebooking_runtime
from app.logs.collection_audit import collection_event

UNCERTAIN = {"outcome": "unavailable", "submission_state": "uncertain", "message": "Check Stedi activity before another submission."}


async def recorded(kind: str, inputs: dict, submit: Callable[[], Awaitable[dict]],
                   *, retry_number: int = 0, reconcile=None) -> dict:
    execution = prebooking_runtime.current.get()
    if not execution:
        return await submit()
    fingerprint = hashlib.sha256(json.dumps(
        [kind, inputs, retry_number],
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if not execution.job_id:
        new = fingerprint not in execution.transaction_receipts
        prior = execution.transaction_receipts.get(fingerprint)
        if new:
            prior = {"submission_state": "uncertain", "_reserved_at": datetime.now(timezone.utc).isoformat()}
            execution.transaction_receipts[fingerprint] = prior
    else:
        try:
            new, prior = await run_in_threadpool(store.begin_transaction, execution.job_id, fingerprint)
        except DatabaseError:
            execution.transaction_states[fingerprint] = "unsubmitted"
            return {"outcome": "unavailable", "submission_state": "unsubmitted"}
    reserved_at = (prior or {}).get("_reserved_at")
    if not new:
        uncertain = prior is None or prior.get("submission_state") == "uncertain"
        if not uncertain:
            execution.transaction_states[fingerprint] = prior.get("submission_state", "confirmed")
            return {key: value for key, value in prior.items() if key != "_reserved_at"}
        execution.transaction_states[fingerprint] = "uncertain"
        response = await reconcile(reserved_at) if reconcile and reserved_at else None
        if response is None:
            collection_event("prebooking_transaction_journal", stage="eligibility", outcome="uncertain", query_kind=kind)
            return UNCERTAIN.copy()
        collection_event("prebooking_transaction_journal", stage="eligibility", outcome="reconciled", query_kind=kind)
    else:
        collection_event("prebooking_transaction_journal", stage="eligibility", outcome="submitting", query_kind=kind)
        execution.transaction_states[fingerprint] = "uncertain"
        try:
            response = await submit()
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            response = {"outcome": "unavailable", "submission_state": "unsubmitted"}
        except httpx.HTTPStatusError as error:
            response = {"outcome": "unavailable", "http_status": error.response.status_code,
                        "submission_state": "uncertain" if error.response.status_code >= 500 else "confirmed_failure"}
        if response.get("submission_state") == "uncertain" and reconcile and reserved_at:
            response = await reconcile(reserved_at) or response
    execution.transaction_states[fingerprint] = response.get("submission_state", "confirmed")
    stored = {**response, "_reserved_at": reserved_at} if reserved_at else response
    if not execution.job_id:
        execution.transaction_receipts[fingerprint] = stored
    else:
        try:
            await run_in_threadpool(store.finish_transaction, execution.job_id, fingerprint, stored)
        except DatabaseError:
            # Received evidence remains usable; the durable reservation still
            # prevents a duplicate if this worker is reclaimed.
            pass
    return response
