"""Exact, checksum-verified cash pricing from the clinic's approved Word source."""
from __future__ import annotations

import hashlib
from pathlib import Path

from app.core import library_files, object_store, staff_store
from app.insurance import commercial, library_pricing, network_participation


def cash_document(practice_id: str, day: str, *, reference: bool = False) -> dict | None:
    practices = [practice_id]
    if network_participation.is_nmct_practice(practice_id):
        practices.extend(key for key in (network_participation.NMCT_PRACTICE_ID,
                         network_participation.NMCT_REGISTERED_PRACTICE_ID) if key != practice_id)
    records = {}
    for practice in practices:
        for doc in staff_store.list_library(practice):
            if (doc.get("kind") != "self_pay" or Path(doc["filename"]).suffix.lower() != ".docx"
                    or not doc.get("sha256") or (not reference and (doc.get("effective_from") and doc["effective_from"] > day
                    or doc.get("effective_to") and doc["effective_to"] < day))):
                continue
            records.setdefault((doc["sha256"], doc.get("effective_from"), doc.get("effective_to")), (practice, doc))
    schedules = []
    for practice, metadata in records.values():
        document = staff_store.get_library(metadata["id"], practice)
        if not document or document.get("sha256") != metadata["sha256"]:
            return None
        content = object_store.get_object_bytes(document["object_key"])
        if hashlib.sha256(content).hexdigest() != document["sha256"]:
            return None
        pages, tables = library_files.structured_content(content, document["filename"])
        compiled = library_pricing.compile_document(document, {"pages": pages, "tables": tables,
                                                            "sha256": document["sha256"]}, [])
        start = compiled.get("effective_from") or (str(document.get("created_at") or "")[:10] if reference else "")
        if not start or not reference and start > day:
            continue
        if any(issue["status"] == "conflict" for issue in compiled["issues"]):
            return None
        rows = [{**row, "schedule_id": document["id"], "schedule_filename": document["filename"],
                 "schedule_effective_from": start}
                for row in compiled["cash"] if reference or not row.get("effective_to") or day <= row["effective_to"]]
        if rows:
            schedules.append({"id": document["id"], "filename": document["filename"], "effective_from": start, "rows": rows})
    if not schedules:
        return None
    if reference:
        schedule_date = max(schedule["effective_from"] for schedule in schedules)
        schedules = [schedule for schedule in schedules if schedule["effective_from"] == schedule_date]
    if len(schedules) == 1:
        return schedules[0]
    return {"id": "clinical-library", "filename": "Approved Clinical Library cash schedules",
            "effective_from": max(schedule["effective_from"] for schedule in schedules),
            "rows": [row for schedule in schedules for row in schedule["rows"]]}


def inspect(practice_id: str, payer: dict, context: dict, payload: dict, lines: list[dict], day: str) -> dict:
    """Load checksum-verified Library evidence and report what matched this inquiry."""
    documents = library_pricing.prepare(practice_id)
    aliases = {commercial._key(payer.get(key)) for key in ("stediId", "primaryPayerId", "displayName")}
    names = {commercial._key(name) for name in commercial.plan_details(payload).get("names") or []}
    codes = {line["code"] for line in lines}
    counts = {"applicable_contracts": 0, "applicable_rates": 0, "unreadable_documents": 0,
              "applicable_requirement_documents": 0}
    for row in documents:
        if (row.get("effective_from") and row["effective_from"] > day
                or row.get("effective_to") and row["effective_to"] < day
                or row.get("kind") in {"era_835", "self_pay"}
                or commercial._key(row.get("payer")) not in (aliases | names) - {""}):
            continue
        document = staff_store.get_library(row["id"], practice_id)
        extracted = (document or {}).get("extraction") or {}
        compiled = extracted.get("compiled") or {}
        if ((row.get("extraction_summary") or {}).get("status") == "needs_retry"
                or not document or not extracted):
            counts["unreadable_documents"] += 1
            continue
        if row["kind"] == "plan_matrix":
            counts["applicable_requirement_documents"] += 1
        for network in compiled.get("networks") or []:
            values = network.get("values") or {}
            if (commercial._key(values.get("plan")) in names and all(values.get(key) == context.get(field)
                    for key, field in (("renderingnpi", "rendering_npi"), ("billingnpi", "billing_npi"),
                                       ("pos", "place_of_service"), ("tin", "tin"), ("locationid", "location_id")))):
                counts["applicable_contracts"] += 1
        counts["applicable_rates"] += sum(
            str(rate.get("code")) in codes and commercial._key(rate.get("plan_matcher")) in names
            and rate.get("place_of_service") == context.get("place_of_service")
            for rate in compiled.get("rates") or [])
    return counts
