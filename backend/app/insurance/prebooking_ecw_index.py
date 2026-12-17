"""Index and live validation of patient-bound eCW Coverage records."""

from __future__ import annotations

import asyncio
import os

import httpx
from fastapi.concurrency import run_in_threadpool

from app.core import ecw_identity_index
from app.insurance import ecw_backend, identity, network_participation, prebooking_ecw, prebooking_identity
from app.insurance.ecw.ecw_coverage import coverage_member_id
from app.insurance.ecw.ecw_fields import _name, _reference

PRACTICE = network_participation.NMCT_REGISTERED_PRACTICE_ID
MAX_CHARTS = 3
READ_SCOPES = ("system/Patient.read", "system/Coverage.read")
VALIDATE_SCOPES = (*READ_SCOPES, "system/RelatedPerson.read", "system/Organization.read")


def key(secret: str, member: str, dob: str) -> str:
    return prebooking_identity._token(secret, ["ecw_policy_locator", PRACTICE, identity.normalized(member), dob])


def secret_key() -> str:
    return os.getenv("COMMERCIAL_EVIDENCE_HMAC_KEY", "").strip()


async def chart_keys(client, issuer: str, token: str, chart: str, secret: str) -> set[str]:
    reference = f"Patient/{chart}"
    patient = await ecw_backend._read(client, issuer, token, reference)
    if patient.get("resourceType") != "Patient" or patient.get("id") != chart:
        raise ecw_backend.EcwBackendError("The eCW chart read did not return the requested patient.")
    dob = identity.birth_date(patient.get("birthDate"))
    if not dob or patient.get("active") is False:
        return set()
    rows = await ecw_backend._search(client, issuer, token, "Coverage", {"patient": chart})
    return {key(secret, member, dob) for row in rows if row.get("resourceType") == "Coverage"
            and row.get("status") == "active" and _reference(row.get("beneficiary")) == reference
            and (member := coverage_member_id(row)) and identity.normalized(member)}


async def validate_chart(client, issuer: str, token: str, chart: str, details: dict,
                         payer: dict, day: str) -> dict | None:
    patient = await ecw_backend._read(client, issuer, token, f"Patient/{chart}")
    first, last = _name(patient)
    if (patient.get("resourceType") != "Patient" or patient.get("id") != chart
            or patient.get("active") is False or patient.get("birthDate") != details["birth_date"]
            or not (first and last)):
        return None
    return await prebooking_ecw._coverage(client, issuer, token, patient,
        {**details, "given_name": first, "family_name": last}, day, payer)


async def resolve(practice: str, details: dict, payer: dict, day: str) -> tuple[dict | None, str]:
    if not network_participation.is_nmct_practice(practice):
        return None, "ecw_scope_not_authorized"
    secret = secret_key()
    if not secret or not ecw_backend.configured():
        return None, "ecw_identity_index_not_configured"
    charts = await run_in_threadpool(ecw_identity_index.candidates,
        PRACTICE, key(secret, details["member_id"], details["birth_date"]), MAX_CHARTS + 1)
    if len(charts) > MAX_CHARTS:
        return None, "identity_conflict"
    if not charts:
        return None, "ecw_identity_index_no_match"
    client_id, issuer = ecw_backend.settings()
    async with httpx.AsyncClient(timeout=4, follow_redirects=False) as client:
        token = await ecw_backend._access_token(client, client_id, issuer, VALIDATE_SCOPES)
        matches = await asyncio.gather(*(validate_chart(client, issuer, token, chart, details, payer, day)
                                        for chart in charts))
    verified = [row for row in matches if row and row.get("member_id")]
    if len(verified) > 1:
        return None, "identity_conflict"
    return (verified[0], "identity_verified") if verified else (None, "ecw_identity_index_stale")
