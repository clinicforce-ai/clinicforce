"""Read patient-safe transaction diagnostics for the current estimate only."""
from __future__ import annotations

import json
import os
from time import time
from uuid import UUID

import boto3
from botocore.config import Config

from app.logs.collection_audit import request_id

_EVENTS = {"prebooking_recovery_attempt", "prebooking_agent_tool", "prebooking_agent_invocation", "prebooking_payer_rejection"}
_STATUS = {"uncertain_submission", "provider_access", "payer_route", "patient_identity",
           "dependent_identity", "visit_date", "payer_rejected", "payer_unavailable", "throttled",
           "request_rejected", "incomplete_payer_evidence", "calculation_evidence", "identity_not_found",
           "identity_conflict", "identity_source_unavailable", "identity_source_deadline", "identity_db_statement_timeout",
           "identity_db_access_denied", "identity_db_schema_missing", "identity_db_unavailable", "object_access_denied",
           "object_not_found", "invalid_digest", "object_scope_mismatch", "source_unavailable",
           "ecw_not_configured", "ecw_deadline", "ecw_source_unavailable", "ecw_member_search_not_advertised",
           "ecw_member_search_unavailable", "ecw_member_search_incomplete"}


def read() -> dict | None:
    group = os.getenv("PREBOOKING_DIAGNOSTICS_LOG_GROUP")
    if not group or not request_id.get():
        return None
    try:
        scoped_id = str(UUID(request_id.get()))
        now = int(time() * 1000)
        response = boto3.client("logs", config=Config(connect_timeout=1, read_timeout=2,
            retries={"max_attempts": 0})).filter_log_events(logGroupName=group,
                filterPattern='{ $.request_id = "' + scoped_id + '" }',
                startTime=now - 120_000, endTime=now, limit=24)
    except Exception:
        return None
    reasons = set()
    http_statuses = set()
    count = 0
    for event in response.get("events") or []:
        try:
            data = json.loads(event.get("message") or "")
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("request_id") != scoped_id or data.get("event") not in _EVENTS:
            continue
        count += 1
        status = data.get("http_status")
        if type(status) is int and 400 <= status <= 599:
            http_statuses.add(status)
        reason = data.get("reason_code")
        if isinstance(reason, str) and reason in _STATUS:
            reasons.add(reason)
    return {"count": count, "reason_codes": sorted(reasons), "http_statuses": sorted(http_statuses)}
