"""Incrementally index authorized eCW Encounter charts without a ClinicForce account."""

from __future__ import annotations

import asyncio
from datetime import date

import httpx
from fastapi.concurrency import contextmanager_in_threadpool, run_in_threadpool

from app.core import ecw_identity_index as store
from app.insurance import ecw_backend, prebooking_bootstrap, prebooking_ecw_index as index
from app.logs.collection_audit import collection_event

POLL_SECONDS = 180
BATCH_SIZE = 8


async def sync_once(today: date, secret: str) -> None:
    async with contextmanager_in_threadpool(store.lease(index.PRACTICE)) as acquired:
        if not acquired:
            return
        day = await run_in_threadpool(store.next_day, index.PRACTICE, today)
        if day is not None:
            try:
                visits = await asyncio.wait_for(ecw_backend.practice_appointment_date(day.isoformat()), 18)
                charts = {row["patient_id"] for row in visits}
            except (asyncio.TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError):
                charts = None
            await run_in_threadpool(store.scanned, index.PRACTICE, day, today, charts)
            collection_event("ecw_identity_sync", practice_id=index.PRACTICE, stage="encounter_scan",
                             outcome="source_error" if charts is None else "complete", count=len(charts or ()))
        chart_ids = await run_in_threadpool(store.due_charts, index.PRACTICE, BATCH_SIZE)
        if chart_ids:
            await refresh(chart_ids, secret)


async def refresh(chart_ids: list[str], secret: str) -> None:
    client_id, issuer = ecw_backend.settings()
    async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
        token = await ecw_backend._access_token(client, client_id, issuer, index.READ_SCOPES)
        complete = 0
        for chart in chart_ids:
            try:
                keys = await asyncio.wait_for(index.chart_keys(client, issuer, token, chart, secret), 8)
            except (asyncio.TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError, ValueError, TypeError):
                keys = None
            await run_in_threadpool(store.replace, index.PRACTICE, chart, keys)
            complete += keys is not None
    collection_event("ecw_identity_sync", practice_id=index.PRACTICE, stage="coverage_refresh",
                     outcome="complete" if complete == len(chart_ids) else "source_error", count=complete)


async def sync_loop() -> None:
    # Give the serving task time to become healthy before beginning background reads.
    await asyncio.sleep(20)
    while True:
        if secret := index.secret_key():
            try:
                await sync_once(date.fromisoformat(prebooking_bootstrap.today()), secret)
            except asyncio.CancelledError:
                raise
            except Exception:
                collection_event("ecw_identity_sync", practice_id=index.PRACTICE,
                                 stage="sync", outcome="source_error")
        await asyncio.sleep(POLL_SECONDS)
