"""Recover a prospective identity without letting the model handle demographics."""

from __future__ import annotations

import asyncio

import httpx
from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.insurance import (ecw_backend, identity, prebooking_agent, prebooking_card_evidence,
                           prebooking_diagnostics, prebooking_ecw, prebooking_ecw_index, prebooking_identity,
                           prebooking_live_identity, prebooking_runtime, stedi_payers)
from app.insurance.ecw.ecw_coverage import coverage_member_id
from app.insurance.ecw.ecw_fields import _name, _reference


async def exact_ecw_policy(practice: str, details: dict, payer: dict, day: str) -> tuple[dict | None, str]:
    """Use a tenant-advertised member-ID search and verify DOB and current coverage."""
    if not prebooking_identity.network_participation.is_nmct_practice(practice):
        return None, "ecw_scope_not_authorized"
    if not ecw_backend.configured():
        return None, "ecw_not_configured"
    client_id, issuer = ecw_backend.settings()
    async with httpx.AsyncClient(timeout=4, follow_redirects=False) as client:
        meta = await client.get(f"{issuer}/metadata", params={"_format": "json"})
        metadata = await ecw_backend._response_json(meta, "eCW capability is unavailable.")
        supported = {item.get("name") for rest in metadata.get("rest", []) for row in rest.get("resource", [])
                     if row.get("type") == "Coverage" for item in row.get("searchParam", [])}
        if not supported.intersection({"identifier", "subscriberid"}):
            return None, "ecw_member_search_not_advertised"
        parameter = "identifier" if "identifier" in supported else "subscriberid"
        token = await ecw_backend._access_token(client, client_id, issuer,
            ("system/Patient.read", "system/Coverage.read", "system/RelatedPerson.read", "system/Organization.read"))
        response = await client.get(f"{issuer}/Coverage", params={parameter: details["member_id"]},
            headers={"Authorization": f"Bearer {token}", "Accept": "application/fhir+json", "Prefer": "handling=strict"})
        bundle = await ecw_backend._response_json(response, "eCW did not complete the exact member search.")
        if bundle.get("resourceType") != "Bundle" or any(link.get("relation") == "next" for link in bundle.get("link", [])):
            return None, "ecw_member_search_incomplete"
        member = identity.normalized(details["member_id"])
        exact = {_reference(row.get("beneficiary")) for row in ecw_backend._entries(bundle)
                 if row.get("resourceType") == "Coverage" and identity.normalized(coverage_member_id(row)) == member}
        if len(exact) > 3:
            return None, "identity_conflict"
        matches = []
        for reference in sorted(ref for ref in exact if ref and ref.startswith("Patient/")):
            patient = await ecw_backend._read(client, issuer, token, reference)
            first, last = _name(patient)
            if (patient.get("resourceType") != "Patient" or reference != f"Patient/{patient.get('id')}"
                    or patient.get("active") is False or patient.get("birthDate") != details["birth_date"]
                    or not (first and last)):
                continue
            candidate = {**details, "given_name": first, "family_name": last}
            policy = await prebooking_ecw._coverage(client, issuer, token, patient, candidate, day, payer)
            if policy and policy.get("member_id"):
                matches.append(policy)
        if len(matches) > 1:
            return None, "identity_conflict"
        return (matches[0], "identity_verified") if matches else (None, "identity_not_found")


async def discover(practice: str, details: dict, payer: dict, day: str, *, confirmed_card: dict | None = None, allow_demographic_fallback: bool = False) -> prebooking_identity.Resolution:
    """Offer independent sources, then reconcile their exact patient-policy matches."""
    local = None
    ecw = None
    indexed = None
    live = None
    use_fallbacks = stedi_payers.original_medicare_route(payer) or allow_demographic_fallback
    live_payer = None if allow_demographic_fallback and not stedi_payers.original_medicare_route(payer) else payer
    use_live = use_fallbacks and ecw_backend.configured()
    use_index = (prebooking_ecw_index.network_participation.is_nmct_practice(practice)
                 and bool(prebooking_ecw_index.secret_key()) and ecw_backend.configured())
    card = None
    classifications = {}
    diagnostics = {}

    async def clinic():
        nonlocal local
        local = await prebooking_identity.resolve(practice, details, payer, day)
        classifications["search_clinic_identity"] = local.outcome

    async def chart():
        nonlocal ecw
        try:
            ecw, code = await asyncio.wait_for(exact_ecw_policy(practice, details, live_payer, day), 6)
        except (TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError, ValueError, TypeError):
            code = "ecw_member_search_unavailable"
        classifications["search_ecw_coverage"] = code

    async def demographics():
        nonlocal live
        try:
            live, code = await asyncio.wait_for(prebooking_live_identity.resolve(practice, details, live_payer, day), 7)
        except (TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError, DatabaseError, ValueError, TypeError):
            code = "ecw_demographic_search_unavailable"
        classifications["search_ecw_demographics"] = code

    async def index():
        nonlocal indexed
        try:
            indexed, code = await asyncio.wait_for(
                prebooking_ecw_index.resolve(practice, details, live_payer, day), 8)
        except (TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError, DatabaseError, ValueError, TypeError):
            code = "ecw_identity_index_unavailable"
        classifications["search_ecw_identity_index"] = code

    async def cards():
        nonlocal card
        async def read():
            found = confirmed_card or await prebooking_card_evidence.recover(practice, details, payer, day)
            if found:
                return found, "identity_verified"
            if use_fallbacks:
                return await prebooking_card_evidence.recover_stored(practice, details, payer)
            return None, "card_match_missing"

        # Correctable rejections may require an eCW document retrieval and OCR.
        # Let those existing bounded reads finish in the background, preserving
        # the fast initial member-only commercial inquiry and remaining tool time.
        budget = 8
        if allow_demographic_fallback:
            execution = prebooking_runtime.current.get()
            budget = min(78, max(8, execution.seconds_left() - 12)) if execution else 78
        try:
            card, code = await asyncio.wait_for(read(), budget)
        except (TimeoutError, httpx.HTTPError, DatabaseError, RuntimeError):
            code = "card_source_unavailable"
        classifications["read_card_evidence"] = code

    async def trace():
        diagnostics.update(await run_in_threadpool(prebooking_diagnostics.read) or {})
        classifications["read_transaction_diagnostics"] = "diagnostic_summary" if diagnostics else "diagnostic_unavailable"

    def decision():
        if (local and local.outcome == "conflict") or "identity_conflict" in classifications.values():
            return "identity_conflict"
        registered = [item for item in (indexed, ecw, live) if item]
        if local and local.details and local.retained_payer_identity:
            # The exact payer-bound person's registration may mislabel the subscriber.
            # Preserve true identity conflicts and validate the payer relationship with the new 271.
            registered = [item for item in registered
                          if not prebooking_identity.registration_role_difference(local.details, item)
                          and not prebooking_identity.registration_mismatch(local.details, item, details)]
        verified = [item for item in ((local.details if local else None), *registered, card) if item]
        if len({prebooking_identity._person_key(item) for item in verified}) > 1:
            return "identity_conflict"
        card_checked = not confirmed_card or "read_card_evidence" in classifications
        index_checked = not use_index or use_live or "search_ecw_identity_index" in classifications
        return "identity_verified" if local and verified and card_checked and index_checked else None

    def tools():
        available = {"search_clinic_identity": clinic, "read_card_evidence": cards, "search_ecw_coverage": chart}
        if use_live:
            available["search_ecw_demographics"] = demographics
        if use_index:
            available["search_ecw_identity_index"] = index
        if classifications:
            available["read_transaction_diagnostics"] = trace
        return available

    def summary():
        return {"cause": "patient_identity", "source_results": dict(classifications), "diagnostics": diagnostics,
                "exact_match_required": True}

    recovery = prebooking_agent.Recovery(stage="identity", max_actions=6)
    await recovery.run(tools, summary, stop=decision,
        report=lambda name, _: {**summary(), "outcome": classifications.get(name, "source_unavailable")})
    if decision() == "identity_conflict":
        return prebooking_identity.Resolution("conflict")
    if local and local.details and local.retained_payer_identity:
        registered = local.policy or indexed or ecw or live
        recovered = local.details
        if registered and prebooking_identity.registration_mismatch(recovered, registered, details):
            recovered = {**recovered, '_fresh_payer_identity': True}
        if (registered and registered.get("given_name") and registered.get("family_name") and prebooking_identity._person_key(registered) == prebooking_identity._person_key(recovered)
                and not recovered.get("subscriber_birth_date") and registered.get("subscriber_birth_date")):
            recovered = {**recovered, "subscriber_birth_date": registered["subscriber_birth_date"]}
        return prebooking_identity.Resolution("matched", recovered, registered, local.dependencies, True)
    if local and local.details and (local.policy or not (indexed or ecw or live)):
        return local
    if indexed:
        return prebooking_identity.Resolution("matched", prebooking_identity._projection(indexed), indexed)
    if ecw:
        return prebooking_identity.Resolution("matched", prebooking_identity._projection(ecw), ecw)
    if live:
        return prebooking_identity.Resolution("matched", prebooking_identity._projection(live), live)
    if card:
        return prebooking_identity.Resolution("matched", card)
    unavailable = (local is None or local.outcome == "unavailable"
                   or any(code.endswith("_unavailable") for name, code in classifications.items()
                          if name != "read_transaction_diagnostics")
                   or "card_source_unavailable" in classifications.values()
                   or "ecw_identity_index_unavailable" in classifications.values())
    dependencies = tuple(code for code in (
        classifications.get("search_ecw_coverage"), classifications.get("search_ecw_identity_index"),
        classifications.get("search_ecw_demographics"),
        classifications.get("read_card_evidence"))
        if code and code != "identity_verified")
    return prebooking_identity.Resolution("unavailable" if unavailable else "missing", dependencies=dependencies)
