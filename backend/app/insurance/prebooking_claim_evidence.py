"""Read-only, chart-bound historical claim evidence for unresolved rates."""
from __future__ import annotations

import hashlib
from fastapi.concurrency import run_in_threadpool

from app.core import staff_store, object_store
from app.insurance import ecw_backend, era835, identity, prebooking_ecw, stedi_financial


def _library_lines(practice: str, claim_ids: list[str], codes: set[str]) -> list[dict]:
    evidence = []
    for document in staff_store.list_library(practice):
        if document.get("kind") != "era_835" or not document.get("sha256"):
            continue
        try:
            content = object_store.get_object_bytes(document["object_key"])
            if hashlib.sha256(content).hexdigest() != document["sha256"]:
                continue
            items = era835.service_allowances(content, set(claim_ids))
        except (ValueError, OSError, RuntimeError):
            continue
        for item in items:
            if item["code"] in codes:
                evidence.append({**item, "document_sha256": document["sha256"]})
    return evidence


async def read(practice: str, details: dict, registered: dict, payer: dict, context: dict,
               lines: list[dict], day: str, *, product: dict | None = None, transport=None) -> dict:
    policy = registered or await prebooking_ecw.corroborate(practice, details, payer, day) or {}
    source = policy.get("source") or {}
    claim_ids = await ecw_backend.fetch_claim_identifiers(source) if source.get("_patient_id") else []
    if not claim_ids:
        return {"status": "historical_claim_identifiers_unavailable"}
    identity = {"billing_npi": context.get("billing_npi"), "tin": context.get("tin"),
                "member_id": details.get("member_id"), "patient_first": details.get("given_name"),
                "patient_last": details.get("family_name"), "claim_identifiers": claim_ids}
    codes = {line["code"] for line in lines}
    files = await run_in_threadpool(_library_lines, practice, claim_ids, codes)
    result = await stedi_financial.fetch_patient_financials(practice, identity, transport=transport)
    from app.insurance import prebooking_historical_rates
    references = await run_in_threadpool(prebooking_historical_rates.scoped_references, practice, details, policy,
        payer, product or {}, context, lines, day, result.get("lines") or [])
    # Keep private receipt identifiers out of the model's evidence summary.
    remittances = [{key: row.get(key) for key in ("code", "modifiers", "allowed_cents", "service_date", "claim_status")}
                   for row in result.get("lines") or [] if row.get("code") in codes and row.get("allowed_cents") is not None]
    return {"status": "historical_allowance_evidence" if files or remittances else result.get("status"),
            "library_allowances": files, "stedi_allowances": remittances, "matched_references": references,
            "transactions_checked": result.get("transactions_checked"), "current_allowance_verified": False}


async def qmb_history(practice: str, details: dict, registered: dict, context: dict, day: str, *, transport=None) -> dict:
    """Only a same-service-date QMB remittance assertion is a current protection proof."""
    source = registered.get("source") or {}
    claim_ids = await ecw_backend.fetch_claim_identifiers(source) if source.get("_patient_id") else []
    if not claim_ids:
        return {"status": "claim_identifiers_unavailable"}
    scope = {"billing_npi": context.get("billing_npi"), "tin": context.get("tin"),
             "member_id": details.get("member_id"), "patient_first": details.get("given_name"),
             "patient_last": details.get("family_name"), "claim_identifiers": claim_ids}
    result = await stedi_financial.fetch_patient_financials(practice, scope, transport=transport)
    dated = [row for row in result.get("lines") or [] if row.get("qmb_remark_codes")]
    for row in dated:
        if (identity.birth_date(row.get("service_date")) == day and row.get("transaction_id")
                and row.get("claim_status") in {"1", "2", "3", "19", "20", "21"}):
            return {"status": "qmb", "source": "Stedi 835 remittance", "service_date": day,
                    "reference": row["transaction_id"], "evidence_ids": row["qmb_remark_codes"]}
    return {"status": "historical_qmb_reported" if dated else result.get("status"),
            "current_protection_verified": False}
