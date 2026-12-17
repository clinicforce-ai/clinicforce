"""Optional progress events on the authenticated pre-booking response."""

from __future__ import annotations

import asyncio
import json
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

MEDIA_TYPE = "application/x-ndjson"
_listener: ContextVar[Callable[[str], None] | None] = ContextVar("prebooking_listener", default=None)
_progress: ContextVar[Progress | None] = ContextVar("prebooking_progress", default=None)


@dataclass
class Progress:
    phase: str | None = None
    listeners: set[Callable[[str], None]] = field(default_factory=set)

    def publish(self, phase: str) -> None:
        if phase != self.phase:
            self.phase = phase
            for listener in self.listeners:
                listener(phase)

    async def wait(self, task: asyncio.Task) -> JSONResponse:
        listener = _listener.get()
        if listener:
            self.listeners.add(listener)
            if self.phase:
                listener(self.phase)
        try:
            return await asyncio.shield(task)
        finally:
            if listener:
                self.listeners.discard(listener)

    async def run(self, operation: Callable[[], Awaitable[JSONResponse]]) -> JSONResponse:
        token = _progress.set(self)
        try:
            return await operation()
        finally:
            _progress.reset(token)


_inflight: dict[tuple, tuple[asyncio.Task[JSONResponse], Progress]] = {}


async def join(key: tuple, operation: Callable[[], Awaitable[JSONResponse]]) -> JSONResponse:
    if running := _inflight.get(key):
        job, progress = running
        return await progress.wait(job)

    progress = Progress()

    async def run():
        try:
            return await progress.run(operation)
        finally:
            _inflight.pop(key, None)

    job = asyncio.create_task(run())
    _inflight[key] = (job, progress)
    return await progress.wait(job)


def publish(phase: str) -> None:
    progress = _progress.get()
    if progress:
        progress.publish(phase)
    elif listener := _listener.get():
        listener(phase)


async def response(request: Request, operation: Callable[[], Awaitable[JSONResponse]]):
    if MEDIA_TYPE not in request.headers.get("accept", ""):
        return await operation()

    async def stream():
        events: asyncio.Queue = asyncio.Queue()

        async def run():
            token = _listener.set(lambda phase: events.put_nowait({"phase": phase}))
            try:
                result = await operation()
                events.put_nowait({"result": json.loads(result.body)})
            except HTTPException as exc:
                events.put_nowait({"error": {"status": exc.status_code, "detail": exc.detail}})
            except Exception:
                events.put_nowait({"error": {"status": 500, "detail": "ClinicForce could not complete the check."}})
            finally:
                events.put_nowait(None)
                _listener.reset(token)

        worker = asyncio.create_task(run())
        try:
            while (event := await events.get()) is not None:
                yield json.dumps(event, separators=(",", ":")) + "\n"
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    return StreamingResponse(stream(), media_type=MEDIA_TYPE, headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Vary": "Accept"})
