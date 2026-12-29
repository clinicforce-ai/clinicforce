"""Autonomous protection evidence research within the existing financial specialist."""
from __future__ import annotations

import asyncio
import httpx
from fastapi.concurrency import run_in_threadpool

from app.insurance import (commercial, prebooking, prebooking_claim_evidence, prebooking_ecw,
                           prebooking_protection_identity, prebooking_recovery, prebooking_secondary,
                           prebooking_state_protection)
from app.logs.collection_audit import collection_event
from app.insurance import stedi_payers


async def bind_retained_protection(client, payload, details, context, day, inquiry_date, ids):
    """Use a matched HETS receipt before pricing, without sending a new inquiry."""
    if (payload.get("_prebooking_medicare_protection") or stedi_payers.original_medicare_271(payload)
            or not prebooking_secondary.protection_relevant(payload)
            or not prebooking.matches_identity(payload, details)):
        return payload
    try:
        proof = await prebooking_secondary.verify_medicare_protection(
            client, payload, details, context, day, inquiry_date, ids, retained_only=True)
    except (httpx.HTTPError, asyncio.TimeoutError, ValueError, TypeError, KeyError):
        return payload
    if proof and proof.get("status") in {"qmb", "not_qmb"}:
        return {**payload, "_prebooking_medicare_protection": proof}
    return payload


async def _lookup_protection(client, evidence, details, context, day, ids, diagnostics):
    """Request a Medicare protection check only. Keep the MA payer as the pricing source."""
    from app.insurance import (discovery_requests, identity, prebooking_bootstrap, prebooking_requirements,
                               prebooking_transactions, stedi_payers)

    settings = getattr(client, "settings", None)
    if (not settings or settings.mode != "production" or not settings.api_key
            or details.get("relationship") != "self" or evidence.get("dependent")
            or not prebooking_secondary.protection_relevant(evidence)
            or stedi_payers.original_medicare_271(evidence)
            or prebooking.evaluate(evidence, details, day)["status"] != "active_today"):
        return None
    today = prebooking_bootstrap.today()
    if day < today:
        diagnostics["mbi_lookup"] = "historical_visit"
        return None
    if not getattr(client, "forwarded_for", None):
        diagnostics["mbi_lookup"] = "request_trace_unavailable"
        return None
    patient = {"patient_first_name": details.get("given_name"), "patient_last_name": details.get("family_name"),
               "patient_birth_date": details.get("birth_date"), "address": prebooking.patient_address(evidence, details)}
    body = discovery_requests.mbi_lookup_body(patient, context, day)
    if not body:
        diagnostics["mbi_lookup"] = "verified_demographics_missing"
        return None
    npi = context["billing_npi"]
    try:
        route = await stedi_payers.search_payer("", ["MBILUNOSSN"], settings.api_key, transport=client.transport)
        if not route or not prebooking_requirements.route_contains(route, "MBILUNOSSN"):
            diagnostics["mbi_lookup"] = "route_unavailable"
            return None
        retained = await asyncio.wait_for(prebooking_protection_identity.lookup_receipts(client, body, route, day), 12)
        if retained is None:
            diagnostics["mbi_lookup"] = "receipt_history_unavailable"
            return None
        if not retained:
            cms = await stedi_payers.search_payer("", ["CMS"], settings.api_key, transport=client.transport)
            if not stedi_payers.original_medicare_route(cms) or not prebooking_requirements.date_supported(cms, today, day):
                diagnostics["mbi_lookup"] = "cms_route_unavailable"
                return None
            for candidate in (route, cms):
                status = await stedi_payers.eligibility_enrollment(candidate["stediId"], npi, settings.api_key,
                                                                    transport=client.transport)
                if status.get("status") != "LIVE":
                    diagnostics["mbi_lookup"] = "lookup_enrollment_required" if candidate is route else "cms_enrollment_required"
                    return None
            reply = await prebooking_transactions.recorded("medicare_identifier", body, lambda: client.check(body))
            if reply.get("outcome") != "complete":
                diagnostics["mbi_lookup"] = "outcome_unknown" if reply.get("submission_state") == "uncertain" else "rejected"
                return None
            retained = [reply.get("payload") or {}]
        proofs, members = [], set()
        for payload in retained:
            member = (payload.get("subscriber") or {}).get("memberId")
            scope = {**details, "member_id": member}
            if (not prebooking_requirements.mbi_format(member)
                    or not stedi_payers.original_medicare_271(payload)
                    or (payload.get("provider") or {}).get("npi") != npi
                    or not prebooking.matches_identity(payload, scope)
                    or commercial.eligibility_errors(payload) or payload.get("dependent")):
                diagnostics["mbi_lookup"] = "unverified_response"
                return None
            members.add(identity.normalized(member))
            proofs.append(prebooking_secondary.scoped_hets_protection(payload, scope, npi, day, day, request_date_verified=True))
            prebooking_recovery.track_check(ids, {"payload": payload})
        statuses = {proof["status"] for proof in proofs}
        if len(members) == 1 and statuses in ({"qmb"}, {"not_qmb"}):
            diagnostics["mbi_lookup"] = "verified"
            return proofs[0]
        diagnostics["mbi_lookup"] = "protection_unconfirmed"
    except (asyncio.TimeoutError, httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
        diagnostics["mbi_lookup"] = "source_unavailable"
    return None


async def verify(client, practice: str, payer: dict, evidence: dict, details: dict, registered: dict,
                 context: dict, day: str, inquiry_date: str | None, ids: list[str], diagnostics: dict,
                 *, portal: bool) -> tuple[dict | None, dict]:
    if not prebooking.matches_identity(evidence, details):
        return None, registered
    members = prebooking_secondary.medicare_member_identifiers(evidence, details)
    pcns = set()
    searched = False

    async def recover_identifiers():
        nonlocal registered, searched
        if searched or portal:
            return
        searched = True
        if not registered.get("member_id"):
            try:
                registered = await asyncio.wait_for(prebooking_ecw.corroborate(practice, details, payer, day), 8) or registered
            except asyncio.TimeoutError:
                pass
        chart_mbis, chart_pcns = prebooking_protection_identity.chart_identifiers(registered, details, day)
        try:
            saved_mbis, saved_pcns = await asyncio.wait_for(run_in_threadpool(
                prebooking_protection_identity.retained_identifiers, practice, details, payer, registered), 6)
        except asyncio.TimeoutError:
            saved_mbis, saved_pcns = set(), set()
        if not members:
            members.update(chart_mbis | saved_mbis)
        pcns.update(chart_pcns | saved_pcns)
        diagnostics["protection_identifiers"] = "conflicting" if len(members) > 1 else "matched" if members else "unavailable"

    if not members:
        await recover_identifiers()
        if not members and not portal:
            try:
                retained = await asyncio.wait_for(prebooking_protection_identity.manager_mbis(
                    client, details, payer, context), 10)
                if retained:
                    members.update(retained)
            except asyncio.TimeoutError:
                pass
    found = None
    if len(members) == 1:
        found = await prebooking_secondary.verify_medicare_protection(client, evidence, details, context,
            day, inquiry_date, ids, verified_member=next(iter(members)))
    elif len(members) > 1:
        found = {"status": "unconfirmed", "reason": "medicare_identifier_conflict"}
    if found:
        diagnostics["medicare_protection"] = found["status"]
        if found.get("reason"):
            diagnostics["medicare_protection_reason"] = found["reason"]
        if found["status"] in {"qmb", "not_qmb"}:
            return found, registered

    # The supported state Acute route requires a known nine-digit PCN. State
    # eligibility can resolve current QMB, including terminated HETS history.
    await recover_identifiers()
    if len(pcns) == 1:
        address = prebooking.patient_address(evidence, details) or {}
        state = await prebooking_state_protection.verify(client, details, context, day, inquiry_date, ids,
                next(iter(pcns)), texas_residence=str(address.get("state") or "").upper() == "TX")
        if state:
            diagnostics["texas_medicaid_protection"] = state["status"]
            if state.get("reason"):
                diagnostics["texas_medicaid_protection_reason"] = state["reason"]
            if state["status"] == "qmb" or state["status"] == "not_qmb" and len(members) <= 1:
                return state, registered
    else:
        diagnostics["texas_medicaid_protection"] = "pcn_conflict" if len(pcns) > 1 else "pcn_unavailable"
    if not portal and registered.get("source"):
        try:
            history = await asyncio.wait_for(prebooking_claim_evidence.qmb_history(
                practice, details, registered, context, day, transport=getattr(client, "transport", None)), 18)
            diagnostics["remittance_protection"] = history["status"]
            if history["status"] == "qmb":
                return history, registered
        except (asyncio.TimeoutError, ValueError, RuntimeError):
            diagnostics["remittance_protection"] = "source_unavailable"
    if not members and not portal and not pcns:
        found = await _lookup_protection(client, evidence, details, context, day, ids, diagnostics)
        if found:
            return found, registered
    collection_event("prebooking_medicare_protection", stage="financial_evidence", outcome="unconfirmed",
                     reason_code=diagnostics.get("mbi_lookup") or diagnostics.get("medicare_protection_reason")
                     or ("hets_unconfirmed" if members else "identifier_unavailable"))
    return found, registered
