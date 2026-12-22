"""Exact, checksum-verified cash pricing from the clinic's approved Word source."""
from __future__ import annotations

import hashlib
from pathlib import Path

from app.core import library_files, library_parsing, object_store, staff_store
from app.insurance import commercial, library_fee_evidence, library_pricing, network_participation, payer_fees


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
        effective = compiled.get("effective_from") or document.get("effective_from")
        start = effective or str(document.get("created_at") or "")[:10]
        if not start or not reference and effective and effective > day:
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


def document_catalog(practice_id: str, payer: dict, payload: dict) -> dict:
    """Expose only practice-owned insurer/plan documents with server-assigned handles."""
    names = {commercial._key(name) for name in commercial.plan_details(payload).get("names") or []}
    aliases = {commercial._key(payer.get(key)) for key in ("displayName", "stediId", "primaryPayerId")}
    payer_names = [str(payer[key]) for key in ("displayName", "stediId", "primaryPayerId") if payer.get(key)]
    documents = []
    for row in staff_store.list_library(practice_id):
        if row.get("kind") in {"era_835", "self_pay"} or not row.get("sha256"):
            continue
        handle = {"id": row["id"], "kind": row["kind"], "sha256": row["sha256"],
                  "effective_from": row.get("effective_from"), "effective_to": row.get("effective_to")}
        if row.get("kind") == "fee_schedule" and Path(row.get("filename", "")).suffix.lower() == ".xlsx":
            # Multi-payer workbooks may intentionally have no single metadata
            # payer. Their exact fee column headings establish reference scope.
            metadata = staff_store.get_library(row["id"], practice_id) or {}
            extracted = metadata.get("extraction") or {}
            if (extracted.get("sha256") == row["sha256"] and library_fee_evidence.contains_payer(
                    extracted.get("tables") or [], payer_names)):
                documents.append({**handle, "fee_workbook_payers": payer_names})
                continue
        if commercial._key(row.get("payer")) in (names | aliases) - {""}:
            documents.append(handle)
            continue
        if (row.get("kind") == "contract" and payer_fees.payer_key(str(payer.get("displayName") or "")) == "uhc"
                and network_participation.nmct_library_contract([row], payer["displayName"],
                    row.get("effective_from") or row.get("effective_to") or "1970-01-01")):
            # The existing exact untagged United Healthcare contract label is a
            # payer association for discovery only. Reading verifies original bytes.
            documents.append(handle)
    return {f"doc_{index}": row for index, row in enumerate(documents[:20])}


def search_document(practice_id: str, document: dict, topic: str, section: str = "general",
                    *, additional_scopes: list[tuple[str, str]] | None = None,
                    codes: list[str] | None = None) -> dict:
    """Read verified text and page provenance without exposing any storage keys."""
    metadata = staff_store.get_library(document["id"], practice_id)
    if not metadata or metadata.get("sha256") != document["sha256"]:
        return {"status": "document_changed"}
    content = object_store.get_object_bytes(metadata["object_key"])
    if hashlib.sha256(content).hexdigest() != document["sha256"]:
        return {"status": "checksum_mismatch"}
    scopes = list(dict.fromkeys([(topic, section), *(additional_scopes or [])]))
    if payer_names := document.get("fee_workbook_payers"):
        # Re-read the checksum-bound original, including merged headers that
        # older stored extractions did not retain. Never pass other payer rows
        # or unrelated workbook sheets into this specialist's evidence.
        _, tables = library_files.structured_content(content, metadata["filename"])
        rows = library_fee_evidence.source_rows(tables, payer_names, codes or []) if any(
            requested_topic == "pricing" for requested_topic, _ in scopes) else []
        return {"status": "read", "sha256": document["sha256"], "kind": document["kind"],
                "fee_rows": rows[:100], "fee_rows_truncated": len(rows) > 100,
                "passages": [], "searched_scopes": scopes}
    extracted = metadata.get("extraction") or {}
    if (extracted.get("sha256") == document["sha256"]
            and extracted.get("version") == library_files.EXTRACTION_VERSION and extracted.get("pages")):
        pages, tables = extracted["pages"], extracted.get("tables") or []
    else:
        pages, tables = library_files.structured_content(content, metadata["filename"])
    from app.insurance.prebooking_public_plans import search_pages
    by_page = library_parsing.tables_by_page({"pages": pages, "tables": tables})
    text_pages = []
    for index, page in enumerate(pages, 1):
        text = str(page.get("text") or "")
        if source_tables := by_page.get(page.get("number", index)):
            row_text = "\n".join(library_parsing.table_text(table) for table in source_tables)
            text = text + "\n" + row_text if Path(metadata["filename"]).suffix.lower() == ".pdf" else row_text
        text_pages.append(text)
    passages = {}
    for requested_topic, requested_section in scopes:
        for passage in search_pages(text_pages, requested_topic, requested_section):
            passages[(passage["page"], passage["text"])] = passage
    return {"status": "read", "sha256": document["sha256"], "kind": document["kind"],
            "passages": list(passages.values()), "searched_scopes": scopes,
            "cover": " ".join(text_pages[:3])[:10000],
            "first_page": text_pages[0][:10000] if text_pages else ""}
