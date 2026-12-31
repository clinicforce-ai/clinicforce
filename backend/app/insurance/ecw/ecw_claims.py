"""Use the practice's advertised FHIR operations and only chart-linked claim IDs."""
from __future__ import annotations

import asyncio
import re
from datetime import date, timedelta
from types import ModuleType

import httpx

from app.insurance.ecw.ecw_fields import _coding, _reference


def _resources(metadata: dict) -> dict:
    return {row["type"]: row for rest in metadata.get("rest", []) for row in rest.get("resource", [])
            if isinstance(row, dict) and row.get("type")}


def _claim_refs(row: dict) -> set[str]:
    refs = set()
    for field in ("supportingInformation", "extension"):
        for item in row.get(field) or []:
            if not isinstance(item, dict):
                continue
            ref = _reference(item.get("valueReference")) or _reference(item)
            if ref and re.fullmatch(r"Claim/[A-Za-z0-9.-]{1,64}", ref) and ref not in {"Claim/.", "Claim/.."}:
                refs.add(ref)
    return refs


async def _charges(backend, client, issuer, token, patient, day, codes):
    """eCW requires the unprefixed patient and encounter IDs together."""
    earliest = (date.fromisoformat(day) - timedelta(days=365)).isoformat()
    visits, timed, failed = await backend._optional_search(client, issuer, token, "Encounter", [
        ("patient", patient), ("date", "ge" + earliest), ("date", "lt" + day)], timeout_seconds=5)
    if timed or failed:
        return {"charge_search": "encounters_unavailable"}, set()
    eligible = [v for v in visits if _reference(v.get("subject")) == "Patient/" + patient
                and v.get("status") in {"completed", "finished"} and v.get("id")
                and earliest <= str((v.get("period") or {}).get("start") or "")[:10] < day]
    eligible.sort(key=lambda v: v["period"]["start"], reverse=True)
    refs, found = set(), set()
    partial = len(eligible) > 12
    for visit in eligible[:12]:
        encounter = visit["id"]
        refs.update(_claim_refs(visit))
        rows, timed, failed = await backend._optional_search(client, issuer, token, "ChargeItem",
            {"subject": patient, "context": encounter}, timeout_seconds=3)
        partial |= bool(timed or failed)
        for row in rows:
            if (row.get("resourceType") != "ChargeItem" or row.get("status") not in {"billable", "billed"}
                    or _reference(row.get("subject")) != "Patient/" + patient
                    or _reference(row.get("context")) != "Encounter/" + encounter):
                continue
            matched = codes.intersection(_coding(row.get("code"), "procedure"))
            if matched:
                found.update(matched)
                refs.update(_claim_refs(row))
    return {"charge_search": "partial" if partial else "complete", "encounters_checked": min(len(eligible), 12),
            "historical_charge_codes": sorted(found)}, refs


async def _claim_rows(backend, client, issuer, client_id, metadata, patient, refs):
    claim = _resources(metadata).get("Claim") or {}
    operations = {row.get("code") for row in claim.get("interaction", [])}
    params = {row.get("name") for row in claim.get("searchParam", [])}
    if "search-type" in operations and "patient" in params:
        token = await backend._access_token(client, client_id, issuer, ("system/Claim.rs",), metadata=metadata)
        rows, timed, unavailable = await backend._optional_search(
            client, issuer, token, "Claim", {"patient": patient}, timeout_seconds=8)
        return rows, bool(timed or unavailable)
    if "read" not in operations:
        return [], True
    token = await backend._access_token(client, client_id, issuer, ("system/Claim.r",), metadata=metadata)
    rows = []
    partial = len(refs) > 12
    for ref in sorted(refs)[:12]:
        response = await client.get(f"{issuer}/{ref}", headers={"Authorization": f"Bearer {token}",
                                                               "Accept": "application/fhir+json"})
        if response.status_code in {401, 403}:
            raise backend.EcwBackendError("Claim access denied.", reason_code="oauth_invalid_scope")
        if response.status_code != 200:
            partial = True
            continue
        row = response.json()
        if row.get("id") == ref.split("/")[1]:
            rows.append(row)
        else:
            partial = True
    return rows, partial


async def claim_search(backend: ModuleType, source: dict, *, transport=None, day=None, codes=None, review=None):
    """Keep denied access, missing resource references and empty claim results separate."""
    patient = source.get("_patient_id")
    if not patient:
        return "chart_unavailable", []
    review = review if review is not None else {}
    try:
        client_id, issuer = backend.settings()
        async with httpx.AsyncClient(timeout=8, follow_redirects=False, transport=transport) as client:
            metadata = await backend.capability_statement(client, issuer)
            resources = _resources(metadata)
            refs = _claim_refs(source)
            if day and codes and {"Encounter", "ChargeItem"} <= resources.keys():
                try:
                    token = await backend._access_token(client, client_id, issuer,
                        ("system/Encounter.read", "system/ChargeItem.read"), metadata=metadata)
                    charges, linked = await asyncio.wait_for(
                        _charges(backend, client, issuer, token, patient, day, codes), 12)
                    review.update(charges)
                    refs.update(linked)
                except (backend.EcwBackendError, httpx.HTTPError, TimeoutError, ValueError, TypeError):
                    review["charge_search"] = "unavailable"
            if "Claim" not in resources:
                return "claim_resource_unavailable", []
            claim = resources["Claim"]
            operations = {row.get("code") for row in claim.get("interaction", [])}
            patient_search = "search-type" in operations and any(p.get("name") == "patient" for p in claim.get("searchParam", []))
            if not patient_search and "read" in operations and not refs:
                return "claim_reference_unavailable", []
            rows, partial = await _claim_rows(backend, client, issuer, client_id, metadata, patient, refs)
        ids = sorted({str(item["value"]) for row in rows if row.get("resourceType") == "Claim"
                      and _reference(row.get("patient")) == "Patient/" + patient
                      and row.get("status") == "active" and row.get("use") == "claim"
                      for item in row.get("identifier", []) if item.get("value")})
        if partial:
            return "claim_search_incomplete", []
        return ("claim_identifiers_found" if ids else "no_claim_identifiers"), ids
    except backend.EcwBackendError as exc:
        return ("claim_scope_denied" if exc.reason_code == "oauth_invalid_scope" else "claim_source_unavailable"), []
    except (httpx.HTTPError, ValueError, TypeError):
        return "claim_source_unavailable", []
