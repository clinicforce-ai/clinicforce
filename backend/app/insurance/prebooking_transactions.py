"""Preserve definitive Stedi replies across restarts of a pre-booking recovery."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable

from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.core import prebooking_recovery_store as store
from app.insurance import prebooking_runtime

UNCERTAIN = {"outcome": "unavailable", "message": "Check Stedi activity before another submission."}


async def recorded(kind: str, inputs: dict, submit: Callable[[], Awaitable[dict]],
                   *, retry_number: int = 0) -> dict:
    execution = prebooking_runtime.current.get()
    if not execution:
        return await submit()
    fingerprint = hashlib.sha256(json.dumps(
        [kind, inputs, retry_number],
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if not execution.job_id:
        if fingerprint in execution.transaction_receipts:
            prior = execution.transaction_receipts[fingerprint]
            return prior if prior is not None else UNCERTAIN.copy()
        execution.transaction_receipts[fingerprint] = None
        reply = await submit()
        execution.transaction_receipts[fingerprint] = reply
        return reply
    try:
        new, prior = await run_in_threadpool(store.begin_transaction, execution.job_id, fingerprint)
    except DatabaseError:
        return UNCERTAIN.copy()
    if not new:
        return prior if prior is not None else UNCERTAIN.copy()
    response = await submit()
    try:
        await run_in_threadpool(store.finish_transaction, execution.job_id, fingerprint, response)
    except DatabaseError:
        # Use received evidence in this execution. A crash leaves the durable
        # submission uncertain and prevents any duplicate replay.
        return response
    return response
