"""Classify Stedi AAA evidence and permitted follow-up without patient data."""
from __future__ import annotations

import re

from app.insurance import commercial

IDENTITY_CODES = frozenset({"15", "33", "58", "65", "67", "71", "72", "73", "74", "75", "76", "78"})
PROVIDER_CODES = frozenset({"35", "41", "43", "44", "45", "46", "47", "48", "49", "50", "51", "52", "53", "97"})
CONNECTIVITY_CODES = frozenset({"42", "80"})
DATE_CODES = frozenset({"56", "57", "60", "61", "62", "63"})
ROUTING_CODES = frozenset({"79", "T4"})

_IDENTITY_WARNINGS = {"request::270::member_id_required", "response::271::placeholder_prefix"}


def payload_of(reply: dict) -> dict:
    payload = reply.get("payload")
    return payload if isinstance(payload, dict) else {}


def codes(payload: dict) -> set[str]:
    return {str(row.get(key)) for row in commercial.eligibility_errors(payload)
            for key in ("code", "errorCode", "industryCode")
            if re.fullmatch(r"[A-Z0-9]{2}", str(row.get(key) or ""))}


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


def _followup(row: dict) -> str:
    return re.sub(r"[^A-Z]", "", str(row.get("followupAction") or row.get("followUpActionCode") or "").upper())


def correctable(payload: dict) -> bool:
    errors = commercial.eligibility_errors(payload)
    return bool(errors) and all(_followup(row) in {"C", "PLEASECORRECTANDRESUBMIT"} for row in errors)


def error_facts(payload: dict) -> list[dict]:
    locations = {"ENVELOPE", "PAYER", "PROVIDER", "SUBSCRIBER", "SUBSCRIBER_BENEFITS", "DEPENDENT", "DEPENDENT_BENEFITS"}
    actions = {"C", "N", "P", "R", "S", "W", "X", "Y", "PLEASECORRECTANDRESUBMIT",
               "RESUBMISSIONNOTALLOWED", "PLEASERESUBMITORIGINALTRANSACTION", "RESUBMISSIONALLOWED"}
    return [{"codes": sorted(codes({"errors": [row]})),
             "location": str(row.get("location")) if str(row.get("location")) in locations else "UNKNOWN",
             "followup": _followup(row) if _followup(row) in actions else "UNKNOWN"}
            for row in commercial.eligibility_errors(payload)[:8]]


def failure_kind(reply: dict) -> str:
    payload = payload_of(reply)
    rejected = codes(payload)
    if payload.get("code") in {"historical_replay_miss", "retained_receipt_conflict"}:
        return payload["code"]
    if reply.get("submission_state") == "unsubmitted":
        return "unsubmitted_request"
    if reply.get("submission_state") == "uncertain":
        return "uncertain_submission"
    if reply.get("outcome") == "payer_mismatch":
        return "payer_route"
    if payload.get("_prebooking_identity_conflict") or "patient_identity" in warning_actions(payload):
        return "patient_identity"
    errors = error_facts(payload)
    if any(row["location"] == "PROVIDER" and set(row["codes"]) & (IDENTITY_CODES | PROVIDER_CODES)
           for row in errors):
        return "provider_access"
    if any(row["location"].startswith("DEPENDENT") and set(row["codes"]) & IDENTITY_CODES for row in errors):
        return "dependent_identity"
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


