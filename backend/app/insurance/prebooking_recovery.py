"""Bounded insurance recovery for one prospective visit."""

from __future__ import annotations

import asyncio
import re

import httpx

from app.core import clinic_store
from app.insurance import commercial, identity, prebooking, prebooking_discovery, stedi_payers


IDENTITY_CODES = frozenset({"65", "67", "71", "72", "73", "75", "76"})
PROVIDER_CODES = frozenset({"41", "43", "52", "97"})
CONNECTIVITY_CODES = frozenset({"42", "80"})
DATE_CODES = frozenset({"62", "63"})
ROUTING_CODES = frozenset({"79"})

_IDENTITY_WARNINGS = {"request::270::member_id_required", "response::271::placeholder_prefix"}


def payload_of(reply: dict) -> dict:
    payload = reply.get("payload")
    return payload if isinstance(payload, dict) else {}


def codes(payload: dict) -> set[str]:
    return {str(row.get(key)) for row in commercial.eligibility_errors(payload)
            for key in ("code", "errorCode", "industryCode")
            if re.fullmatch(r"\d{2}", str(row.get(key) or ""))}


def warning_actions(payload: dict) -> set[str]:
    actions = set()
    for warning in payload.get("warnings") or []:
        if not isinstance(warning, dict):
            continue
        code = warning.get("code")
        if not isinstance(code, str):
            continue
        if code in _IDENTITY_WARNINGS:
            actions.add("patient_identity")
        elif code == "request::unsupported_field_names":
            paths = re.findall(r"`(/[^\s`]+)`", str(warning.get("description") or ""))
            if any(path.startswith(("/subscriber/", "/dependent", "/provider/", "/encounter/")) for path in paths):
                actions.add("evidence_fields_omitted")
    return actions


def track_check(ids: list[str], reply: dict) -> None:
    check_id = payload_of(reply).get("id")
    if isinstance(check_id, str) and re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", check_id) and check_id not in ids:
        ids.append(check_id)


def _retryable(reply: dict) -> bool:
    status = reply.get("http_status")
    payload = payload_of(reply)
    rejected = codes(payload)
    if rejected and rejected <= CONNECTIVITY_CODES | {"79"} and rejected & CONNECTIVITY_CODES:
        actions = {re.sub(r"[^A-Z]", "", str(row.get("followupAction") or row.get("followUpActionCode") or "").upper())
                   for row in commercial.eligibility_errors(payload)}
        return actions <= {"", "P", "R", "PLEASERESUBMITORIGINALTRANSACTION", "RESUBMISSIONALLOWED"}
    return status in {429, 503} and not rejected and not payload.get("id")


async def check(client, details: dict, payer: dict, provider: dict, inquiry_date: str | None,
                ids: list[str], category: str = "30", *, retry: bool = False) -> dict:
    body = prebooking.request_body(details, payer, provider, service_type=category, service_date=inquiry_date)
    try:
        reply = await client.check(body)
        track_check(ids, reply)
        if retry and _retryable(reply):
            await asyncio.sleep(0.5)
            reply = await client.check(body)
            track_check(ids, reply)
        return reply
    except (httpx.HTTPError, ValueError, TypeError):
        return {"outcome": "unavailable"}


async def general_check(client, details: dict, payer: dict, rendering_npi: str | None,
                        billing_npi: str | None, api_key: str, inquiry_date: str | None,
                        ids: list[str]) -> tuple[dict, dict]:
    npi = billing_npi if stedi_payers.original_medicare_route(payer) else rendering_npi
    if not clinic_store.valid_npi(str(npi or "")):
        return {}, {"outcome": "unavailable", "message": "ClinicForce has no eligible provider NPI for this payer."}
    try:
        if stedi_payers.enrollment_required(payer) and not await stedi_payers.eligibility_enrolled(
                payer["stediId"], npi, api_key):
            return {}, {"outcome": "unavailable", "message": stedi_payers.enrollment_error(payer)}
    except (httpx.HTTPError, ValueError, TypeError):
        return {}, {"outcome": "unavailable", "message": "Payer enrollment could not be established."}
    provider = {"npi": npi}
    if details.get("remote_pos"):
        provider["prebooking_pos"] = details["remote_pos"]
    return provider, await check(client, details, payer, provider, inquiry_date, ids, retry=True)


async def discover(details: dict, npi: str, api_key: str, service_date: str,
                   payer: dict | None = None, *, replacement: bool = False) -> tuple[dict, dict] | None:
    if not all(details.get(key) for key in ("given_name", "family_name", "birth_date")):
        return None
    inquiry = {**details, "service_date": service_date,
               "member_id": "" if replacement else details.get("member_id", "")}
    try:
        match = await asyncio.wait_for(prebooking_discovery.lookup(inquiry, npi, api_key), 12)
        if match.get("status") == "pending" and match.get("discovery_id"):
            match = await asyncio.wait_for(prebooking_discovery.lookup(
                {**inquiry, "discovery_id": match["discovery_id"]}, npi, api_key), 6)
        if match.get("status") != "matched" or not match.get("member_id"):
            return None
        if (payer and payer.get("stediId") == match["payer_id"]
                and identity.normalized(details.get("member_id")) == identity.normalized(match["member_id"])
                and details.get("relationship") == match.get("relationship")
                and all(identity.normalized(details.get(field)) == identity.normalized(match.get(field))
                        for field in ("subscriber_given_name", "subscriber_family_name", "subscriber_birth_date")
                        if details.get("relationship") == "dependent")):
            return None
        routed = await stedi_payers.search_payer("", [match["payer_id"]], api_key)
        if not routed or routed.get("stediId") != match["payer_id"]:
            return None
    except (asyncio.TimeoutError, httpx.HTTPError, ValueError, TypeError, KeyError):
        return None
    return {**details, **{key: match.get(key) or "" for key in (
        "payer_id", "member_id", "subscriber_given_name", "subscriber_family_name")},
        "relationship": "dependent" if match.get("relationship") == "dependent" else "self",
        "subscriber_birth_date": match.get("subscriber_birth_date")}, routed


def normalize_member(details: dict) -> dict:
    """Remove the printed issuer marker without changing the rest of the member ID."""
    member = details.get("member_id") or ""
    corrected = re.fullmatch(r"\(80840\)\s*:?\s*([A-Za-z0-9][A-Za-z0-9-]{1,79})", member)
    return {**details, "member_id": corrected[1]} if corrected else details


def failure_kind(reply: dict) -> str:
    payload = payload_of(reply)
    rejected = codes(payload)
    if "patient_identity" in warning_actions(payload):
        return "patient_identity"
    for group, action in ((PROVIDER_CODES, "provider_access"), (ROUTING_CODES, "payer_route"),
                          (DATE_CODES, "visit_date"), (IDENTITY_CODES, "patient_identity"),
                          (CONNECTIVITY_CODES, "payer_unavailable")):
        if rejected & group:
            return action
    return {400: "request_rejected", 401: "provider_access", 403: "provider_access",
            404: "payer_route", 413: "request_rejected", 429: "throttled",
            451: "payer_restricted", 500: "payer_unavailable",
            503: "payer_unavailable", 504: "uncertain_submission"}.get(
                reply.get("http_status"), "uncertain_submission" if reply.get("outcome") == "unavailable"
                else "incomplete_payer_evidence")


async def benefits_administrator(payload: dict, payer: dict, npi: str,
                                 api_key: str) -> dict | None:
    plan = commercial.plan_details(payload)
    verifier = plan.get("verification_payer") or {}
    name, payer_id = verifier.get("name"), verifier.get("payer_id")
    if not name or not payer_id or payer_id in {payer.get("stediId"), payer.get("primaryPayerId")}:
        return None
    try:
        routed = await stedi_payers.search_payer(name, [payer_id], api_key)
        if (not routed or not stedi_payers._same_name(name, routed.get("displayName") or "", [])
                or routed.get("stediId") == payer.get("stediId")
                or stedi_payers.original_medicare_route(routed)):
            return None
        if stedi_payers.enrollment_required(routed) and not await stedi_payers.eligibility_enrolled(
                routed["stediId"], npi, api_key):
            return None
        return routed
    except (httpx.HTTPError, ValueError, TypeError):
        return None
