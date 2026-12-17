"""Exact, checksum-verified cash pricing from the clinic's approved Word source."""
from __future__ import annotations

import hashlib
from pathlib import Path

from app.core import library_files, object_store, staff_store
from app.insurance import library_pricing, network_participation


def cash_document(practice_id: str, day: str) -> dict | None:
    practices = [practice_id]
    if network_participation.is_nmct_practice(practice_id):
        practices.extend(key for key in (network_participation.NMCT_PRACTICE_ID,
                         network_participation.NMCT_REGISTERED_PRACTICE_ID) if key != practice_id)
    records = {}
    for practice in practices:
        for doc in staff_store.list_library(practice):
            if (doc.get("kind") != "self_pay" or Path(doc["filename"]).suffix.lower() != ".docx"
                    or not doc.get("sha256") or doc.get("effective_from") and doc["effective_from"] > day
                    or doc.get("effective_to") and doc["effective_to"] < day):
                continue
            records.setdefault((doc["sha256"], doc.get("effective_from"), doc.get("effective_to")), (practice, doc))
    if len(records) != 1:
        return None
    practice, metadata = next(iter(records.values()))
    document = staff_store.get_library(metadata["id"], practice)
    if not document or document.get("sha256") != metadata["sha256"]:
        return None
    content = object_store.get_object_bytes(document["object_key"])
    if hashlib.sha256(content).hexdigest() != document["sha256"]:
        return None
    pages, tables = library_files.structured_content(content, document["filename"])
    compiled = library_pricing.compile_document(document, {"pages": pages, "tables": tables,
                                                        "sha256": document["sha256"]}, [])
    start = compiled.get("effective_from")
    if not start or start > day or any(issue["status"] == "conflict" for issue in compiled["issues"]):
        return None
    rows = [{**row, "schedule_id": document["id"], "schedule_filename": document["filename"],
             "schedule_effective_from": start}
            for row in compiled["cash"] if not row.get("effective_to") or day <= row["effective_to"]]
    return {"id": document["id"], "filename": document["filename"], "effective_from": start, "rows": rows}
