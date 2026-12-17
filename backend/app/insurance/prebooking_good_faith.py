"""Build a written self-pay estimate when the clinic and visit fields are available."""

from __future__ import annotations

import asyncio
import re
from datetime import date

import httpx
from fastapi.concurrency import run_in_threadpool

from app.insurance import commercial_store, ecw_backend, identity
from app.insurance.ecw.ecw_fields import _phone


async def _location(location_id: str) -> dict | None:
    client_id, issuer = ecw_backend.settings()
    async with httpx.AsyncClient(timeout=3, follow_redirects=False) as client:
        token = await ecw_backend._access_token(client, client_id, issuer, ecw_backend.SCOPES)
        row = await ecw_backend._read(client, issuer, token, f"Location/{location_id}")
    if row.get("resourceType") != "Location" or row.get("id") != location_id or row.get("status") == "inactive":
        return None
    return row


async def _organizational_npi(npi: str, organization: str) -> bool:
    async with httpx.AsyncClient(timeout=3, follow_redirects=False) as client:
        response = await client.get("https://npiregistry.cms.hhs.gov/api/",
                                    params={"version": "2.1", "number": npi})
        response.raise_for_status()
        rows = response.json().get("results") or []
    if len(rows) != 1:
        return False
    row = rows[0]
    basic = row.get("basic") or {}
    return (str(row.get("number")) == npi and row.get("enumeration_type") == "NPI-2"
            and basic.get("status") == "A" and identity.normalized(basic.get("organization_name"))
            == identity.normalized(organization))


async def estimate(clinic: dict, profile, service_date: str, visit: str,
                   items: list[dict], total: int) -> dict | None:
    if (not items or not ecw_backend.configured()
            or sum(item["amount_cents"] for item in items) != total
            or any(not re.fullmatch(r"(?:[A-Z][0-9]{4}|[0-9]{4}[0-9A-Z])", item["code"]) for item in items)):
        return None
    try:
        rows = await run_in_threadpool(commercial_store.list_networks, clinic["id"])
        offices = {(row.get("location_id"), row.get("billing_npi"), row.get("tin"), row.get("organization_name"))
                   for row in rows if row.get("status") == "verified" and row.get("place_of_service") == "11"
                   and (not row.get("effective_from") or str(row["effective_from"]) <= service_date)
                   and (not row.get("effective_to") or service_date <= str(row["effective_to"]))
                   and row.get("billing_npi") == clinic.get("npi")}
        if len(offices) != 1:
            return None
        location_id, npi, tin, organization = offices.pop()
        if (not re.fullmatch(r"[A-Za-z0-9.\-]{1,200}", str(location_id or ""))
                or not re.fullmatch(r"\d{2}-?\d{7}", str(tin or "")) or not organization):
            return None
        location, organizational = await asyncio.wait_for(
            asyncio.gather(_location(location_id), _organizational_npi(npi, organization)), 4)
    except (asyncio.TimeoutError, ecw_backend.EcwBackendError, httpx.HTTPError, ValueError, TypeError):
        return None
    if not location or not organizational:
        return None
    address = location.get("address") or {}
    phone = _phone(location)
    if not all((address.get("line"), address.get("city"), address.get("state"), address.get("postalCode"), phone)):
        return None
    return {"patient": f"{profile.given_name} {profile.family_name}", "birth_date": profile.birth_date,
            "issued_on": date.today().isoformat(), "service_date": service_date, "visit": visit,
            "organization": organization, "npi": npi, "tin": tin, "phone": phone,
            "address": ", ".join([*address["line"], address["city"], address["state"], address["postalCode"]])}
