"""Patient consent for TEFCA Individual Access Services via PRISMANet."""

from __future__ import annotations

import asyncio
import os
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.api.routers.idme import _authenticate
from app.api.settings import PUBLIC_BASE_URL
from app.core import patient_ias
from app.core import patient_ias_imports


router = APIRouter(prefix="/api/patient/tefca", tags=["patient-tefca"])
PRIVATE_HEADERS = {"Cache-Control": "no-store"}


class IasConsentRequest(BaseModel):
    accepted: Literal[True]
    notice_version: str


def _require_same_origin(request: Request) -> None:
    if request.headers.get("origin") != PUBLIC_BASE_URL:
        raise HTTPException(403, "Care connection changes must come from ClinicForce")


@router.get("/status", description="Return the signed-in patient's IAS consent and recent audit events. No claims or records are returned.")
async def ias_status(request: Request) -> JSONResponse:
    patient_id = await _authenticate(request)
    current = await asyncio.to_thread(patient_ias.status, patient_id)
    imports = await asyncio.to_thread(patient_ias_imports.list_summaries, patient_id)
    return JSONResponse(
        {
            **current,
            "available": patient_ias.available(),
            "current_notice_version": patient_ias.NOTICE_VERSION,
            "notice_url": os.getenv("PRISMANET_IAS_NOTICE_URL", "") if patient_ias.available() else None,
            "imports": imports,
        },
        headers=PRIVATE_HEADERS,
    )


@router.post("/consent", description="Record express consent for PRISMANet IAS record queries after the integration is enabled.")
async def grant_ias_consent(body: IasConsentRequest, request: Request) -> JSONResponse:
    _require_same_origin(request)
    patient_id = await _authenticate(request)
    if not patient_ias.available():
        raise HTTPException(503, "PRISMANet records access is not available")
    if body.notice_version != patient_ias.NOTICE_VERSION:
        raise HTTPException(409, "Review the current consent notice")
    await asyncio.to_thread(patient_ias.grant, patient_id, body.notice_version)
    return await ias_status(request)


@router.delete("/consent", description="Revoke future PRISMANet IAS queries and keep a bounded audit trail.")
async def revoke_ias_consent(request: Request) -> JSONResponse:
    _require_same_origin(request)
    patient_id = await _authenticate(request)
    await asyncio.to_thread(patient_ias.revoke, patient_id)
    return await ias_status(request)
