"""Structured, patient-safe events for the eCW arrival estimate in CloudWatch."""

from __future__ import annotations

import json
import logging
import re
from contextvars import ContextVar
from datetime import datetime, timezone
from uuid import UUID


request_id: ContextVar[str] = ContextVar("collection_request_id", default="")
logger = logging.getLogger("clinicforce.collection_audit")
logger.setLevel(logging.INFO)
logger.propagate = False
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)


def _uuid(value: str | None) -> str | None:
    try:
        return str(UUID(value)) if value else None
    except (TypeError, ValueError, AttributeError):
        return None


def _code(value: str | None) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value) else None


def collection_event(event: str, *, practice_id: str | None = None, intake_id: str | None = None,
                     case_id: str | None = None, staff_id: str | None = None,
                     stage: str | None = None, outcome: str | None = None,
                     resource: str | None = None, query_kind: str | None = None,
                     reason_code: str | None = None, status: str | None = None,
                     basis: str | None = None, source: str | None = None,
                     payment_mode: str | None = None, emg_state: str | None = None,
                     amount_cents: int | None = None, count: int | None = None,
                     emg_min_cents: int | None = None, emg_max_cents: int | None = None,
                     cash_min_cents: int | None = None, cash_max_cents: int | None = None,
                     duration_ms: int | None = None, revision: int | None = None,
                     page: int | None = None,
                     http_status: int | None = None,
                     cloudfront_request_id: str | None = None,
                     tool_arguments: dict | None = None,
                     evidence_digest: str | None = None,
                     step: int | None = None, lease: int | None = None,
                     offered_tools: list[str] | None = None, tool_options: dict | None = None,
                     evidence_paths: list[str] | None = None, financial_values: dict | None = None) -> None:
    """Only opaque UUIDs, fixed codes and numeric facts may enter this log."""
    if not _code(event):
        raise ValueError("Collection audit events require a fixed code")
    data = {"at": datetime.now(timezone.utc).isoformat(), "event": event,
            "request_id": request_id.get()}
    if isinstance(cloudfront_request_id, str) and re.fullmatch(r"[A-Za-z0-9_+=/-]{16,128}", cloudfront_request_id):
        data["cloudfront_request_id"] = cloudfront_request_id
    for key, value in {"practice_id": practice_id, "intake_id": intake_id,
                       "case_id": case_id, "staff_id": staff_id}.items():
        if safe := _uuid(value):
            data[key] = safe
    for key, value in {"stage": stage, "outcome": outcome, "reason_code": reason_code,
                       "resource": resource, "query_kind": query_kind,
                       "status": status, "basis": basis, "source": source,
                       "payment_mode": payment_mode, "emg_state": emg_state}.items():
        if safe := _code(value):
            data[key] = safe
    for key, value in {"amount_cents": amount_cents, "count": count,
                       "emg_min_cents": emg_min_cents, "emg_max_cents": emg_max_cents,
                       "cash_min_cents": cash_min_cents, "cash_max_cents": cash_max_cents,
                       "duration_ms": duration_ms, "revision": revision,
                       "page": page,
                       "http_status": http_status, "step": step, "lease": lease}.items():
        if type(value) is int:
            data[key] = value
    if isinstance(evidence_digest, str) and re.fullmatch(r"[0-9a-f]{64}", evidence_digest):
        data["evidence_digest"] = evidence_digest
    if offered_tools is not None:
        data["offered_tools"] = [value for value in offered_tools[:50] if _code(value)]
    if evidence_paths:
        data["evidence_paths"] = [value for value in evidence_paths[:60] if isinstance(value, str) and
            re.fullmatch(r"(?:(?:inquiry:[0-9a-f]{16}:|primary:|linked:)?(?:plans\[\d{1,3}\]\.benefits\.[A-Za-z]{1,35}\[\d{1,4}\]|benefitsInformation\[\d{1,4}\]|x12:EB:\d{1,5}))", value)]
    if financial_values:
        keys = {"allowed_cents", "patient_cents", "plan_cents", "copay_cents", "deductible_remaining_cents",
                "oop_remaining_cents", "charged_deductible_cents", "charged_copay_cents", "charged_coinsurance_cents",
                "minimum_cents", "maximum_cents", "oop_floor_cents", "encounter_upper_cents"}
        data["financial_values"] = {key: value for key, value in financial_values.items() if key in keys and type(value) is int}
        percent = financial_values.get("coinsurance_percent")
        if isinstance(percent, str) and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,4})?", percent) and float(percent) <= 100:
            data["financial_values"]["coinsurance_percent"] = percent
    if tool_arguments or tool_options:
        # These argument fields are server-enumerated service or evidence handles.
        # Never serialize arbitrary model text, public query strings or identifiers.
        patterns = {"category": r"[A-Z0-9]{1,3}", "line": r"[A-Z0-9]{5}:[0-9]{1,3}",
                    "topic": r"[a-z_]{1,40}", "document": r"doc_[0-9]{1,3}",
                    "section": r"[a-z_]{1,40}", "rule": r"rule_[0-9]{1,4}"}
        safe = {key: value for key, value in (tool_arguments or {}).items() if key in patterns
                and isinstance(value, str) and re.fullmatch(patterns[key], value)}
        if safe:
            data["tool_arguments"] = safe
        if tool_options:
            data["tool_options"] = {name: {key: [value for value in values[:80] if isinstance(value, str) and re.fullmatch(patterns[key], value)]
                for key, values in options.items() if key in patterns and isinstance(values, list)}
                for name, options in tool_options.items() if _code(name) and isinstance(options, dict)}
    logger.info(json.dumps(data, separators=(",", ":")))
