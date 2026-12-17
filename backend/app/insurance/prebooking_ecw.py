"""Resolve prospective policies from linked or exact eCW charts."""

from __future__ import annotations

import asyncio

import httpx
from psycopg import Error as DatabaseError
from fastapi.concurrency import run_in_threadpool

from app.core import staff_store
from app.insurance import cpt_rules, ecw_backend, identity, network_participation, stedi_payers
from app.insurance.ecw.ecw_coverage import coverage_member_id, coverage_subscriber
from app.insurance.ecw.ecw_coverage_fields import _relationship
from app.insurance.ecw.ecw_fields import _coding, _display, _name, _period_contains, _reference


def _linked_patient(practice_id: str, details: dict, portal_patient_id: str | None) -> dict | None:
    if not portal_patient_id and details.get("given_name") and details.get("family_name"):
        matches = staff_store.find_patients(practice_id, "", details["given_name"], details["family_name"],
                                            details["birth_date"])
        if len(matches) == 1 and matches[0].get("identity_status") == "confirmed":
            return matches[0]
        return None

    member = identity.normalized(details.get("member_id"))
    if portal_patient_id:
        identity_condition = "i.source = 'patient_upload' AND i.source_portal_patient_id = %s " \
            "AND lower(p.given_name) = lower(%s) AND lower(p.family_name) = lower(%s)"
        params = (portal_patient_id, details["given_name"], details["family_name"])
    elif member and member.isascii():
        identity_condition = "regexp_replace(lower(i.fields->>'member_id'), '[^a-z0-9]', '', 'g') = %s"
        params = (member,)
    else:
        return None
    with staff_store._connection() as connection:
        rows = connection.execute(f"""SELECT DISTINCT p.id, p.ecw_patient_id, p.given_name, p.family_name
            FROM staff_patients p JOIN staff_intakes i ON i.practice_id = p.practice_id
                AND p.id = COALESCE(i.patient_id, i.expected_patient_id, i.auto_patient_id)
            WHERE p.practice_id = %s AND p.birth_date = %s AND p.identity_status = 'confirmed'
                AND p.ecw_patient_id IS NOT NULL AND {identity_condition}
            LIMIT 2""", (practice_id, details["birth_date"], *params)).fetchall()
    return rows[0] if len(rows) == 1 else None


async def policy(practice_id: str, details: dict, service_date: str,
                 *, portal_patient_id: str | None = None) -> dict | None:
    if not ecw_backend.configured() or not details.get("birth_date"):
        return None
    try:
        linked = await run_in_threadpool(_linked_patient, practice_id, details, portal_patient_id)
        if not linked or not linked.get("ecw_patient_id"):
            return None
        verified = {**details, "given_name": linked["given_name"], "family_name": linked["family_name"]}
        return await asyncio.wait_for(_policy(linked["ecw_patient_id"], verified, service_date), 6)
    except (asyncio.TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError, DatabaseError, ValueError, TypeError):
        return None


async def _policy(patient_id: str, details: dict, service_date: str) -> dict | None:
    client_id, issuer = ecw_backend.settings()
    reference = f"Patient/{patient_id}"
    async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
        token = await ecw_backend._access_token(client, client_id, issuer, ecw_backend.SCOPES)
        patient = await ecw_backend._read(client, issuer, token, reference)
        first, last = _name(patient)
        if (patient.get("id") != patient_id or patient.get("birthDate") != details["birth_date"]
                or identity.normalized(first) != identity.normalized(details["given_name"])
                or identity.normalized(last) != identity.normalized(details["family_name"])):
            return None
        return await _coverage(client, issuer, token, patient, details, service_date)


async def corroborate(practice_id: str, details: dict, payer: dict, service_date: str) -> dict | None:
    # The backend token is for the configured NMCT issuer. Unlinked searches are only authorized there.
    if not network_participation.is_nmct_practice(practice_id) or not ecw_backend.configured():
        return None
    try:
        return await asyncio.wait_for(_demographic_policy(details, payer, service_date), 6)
    except (asyncio.TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError, ValueError, TypeError):
        return None


async def _demographic_policy(details: dict, payer: dict, service_date: str) -> dict | None:
    client_id, issuer = ecw_backend.settings()
    async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
        token = await ecw_backend._access_token(client, client_id, issuer, ecw_backend.SCOPES)
        params = {"given": details["given_name"], "family": details["family_name"],
                  "birthdate": details["birth_date"]}
        matches = await ecw_backend._search(client, issuer, token, "Patient", params)
        expected = tuple(map(identity.normalized, (params["given"], params["family"])))
        exact = {row["id"]: row for row in matches if row.get("id") and row.get("active") is not False
                 and row.get("birthDate") == params["birthdate"]
                 and tuple(map(identity.normalized, _name(row))) == expected}
        if len(exact) != 1:
            return None
        return await _coverage(client, issuer, token, next(iter(exact.values())), details, service_date, payer)


def matches_payer(name: str, payer: dict) -> bool:
    if stedi_payers._same_name(name, payer.get("displayName") or "", []):
        return True
    return stedi_payers.original_medicare_route(payer) and identity.normalized(name) in {
        "cms", "medicare", "medicarepartb", "originalmedicare", "medicareoftexas", "medicareoftexaspartb",
        "medicaretexas", "medicaretx", "nationalcentersformedicaremedicaidservices",
    }


async def _coverage(client, issuer, token, patient, details, service_date, payer=None) -> dict | None:
    patient_id = patient["id"]
    reference = f"Patient/{patient_id}"
    rows = await ecw_backend._search(client, issuer, token, "Coverage", {"patient": patient_id})
    active = [row for row in rows if _reference(row.get("beneficiary")) == reference
              and row.get("status") == "active" and _period_contains(row, service_date)]
    member = identity.normalized(details.get("member_id"))
    if payer and member:
        matches = [row for row in active if identity.normalized(coverage_member_id(row)) == member]
    else:
        matches = active
    if len(matches) != 1:
        return {"multiple": True} if len(active) > 1 else None
    coverage = matches[0]
    if member and identity.normalized(coverage_member_id(coverage)) != member:
        return None
    subscriber_ref = _reference(coverage.get("subscriber")) or ""
    resolved = {}
    if subscriber_ref.startswith(("Patient/", "RelatedPerson/")) and subscriber_ref != reference:
        resolved[subscriber_ref] = await ecw_backend._read(client, issuer, token, subscriber_ref)
    subscriber = coverage_subscriber(coverage, patient, resolved)
    payors = coverage.get("payor") or []
    payor = payors[0] if len(payors) == 1 else {}
    payer_ref = _reference(payor) or ""
    payer_name = payor.get("display")
    if not payer_name and payer_ref.startswith("Organization/"):
        payer_name = _display(await ecw_backend._read(client, issuer, token, payer_ref))
    first, last = _name(subscriber)
    relation = _relationship(coverage)
    member_id = coverage_member_id(coverage)
    if not (relation and member_id and first and last) or payer and not matches_payer(payer_name or "", payer):
        return None
    answer = {"member_id": member_id, "insurer_text": payer_name,
              "given_name": details["given_name"], "family_name": details["family_name"],
              "relationship": "self" if relation == "18" else "dependent",
              "subscriber_given_name": first, "subscriber_family_name": last,
              "subscriber_birth_date": subscriber.get("birthDate"),
              "source": {"_patient_id": patient_id, "coverage_id": coverage.get("id")}}
    if payer:
        answer["multiple"] = len(active) > 1
    return answer


async def saved_coverage(policy: dict, payer: dict, service_date: str) -> dict:
    if not matches_payer(policy.get("insurer_text") or "", payer):
        return {}
    try:
        return await asyncio.wait_for(ecw_backend.fetch_saved_eligibility(policy["source"], service_date), 5)
    except (asyncio.TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError, ValueError, TypeError):
        return {}


async def planned_study(practice_id: str, details: dict, service_date: str) -> list[dict]:
    """Recover exact dated orders from an already linked patient when the requested scope is unclear."""
    if not ecw_backend.configured():
        return []
    try:
        matches = await run_in_threadpool(staff_store.find_patients, practice_id, "",
            details["given_name"], details["family_name"], details["birth_date"])
        if len(matches) != 1 or matches[0].get("identity_status") != "confirmed":
            return []
        patient_id = matches[0].get("ecw_patient_id")
        if not patient_id:
            return []
        client_id, issuer = ecw_backend.settings()
        async with httpx.AsyncClient(timeout=4, follow_redirects=False) as client:
            token = await asyncio.wait_for(ecw_backend._access_token(client, client_id, issuer, ecw_backend.SCOPES), 4)
            rows, _, _ = await asyncio.wait_for(ecw_backend._optional_search(
                client, issuer, token, "ServiceRequest", {"patient": patient_id}), 4)
    except (asyncio.TimeoutError, ecw_backend.EcwBackendError, httpx.HTTPError, ValueError, TypeError):
        return []
    candidates = set()
    for row in rows:
        if (row.get("status") != "active" or row.get("intent") != "order"
                or _reference(row.get("subject")) != f"Patient/{patient_id}"
                or str(row.get("occurrenceDateTime") or "")[:10] != service_date):
            continue
        codes = set(_coding(row.get("code"), "procedure"))
        if len(codes) == 1 and codes <= cpt_rules.NCS_CODES | cpt_rules.EMG_ADD_ONS:
            candidates.update(codes)
    if len(candidates & cpt_rules.NCS_CODES) != 1 or len(candidates & cpt_rules.EMG_ADD_ONS) != 1:
        return []
    return [{"code": code, "units": 1} for code in sorted(candidates)]
