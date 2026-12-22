"""Autonomous protection evidence research within the existing financial specialist."""
from __future__ import annotations

import asyncio
from fastapi.concurrency import run_in_threadpool

from app.insurance import (prebooking, prebooking_claim_evidence, prebooking_ecw, prebooking_protection_identity,
                           prebooking_secondary, prebooking_state_protection)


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
    return found, registered
