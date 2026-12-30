"""Practice patient dashboard grouping and counts."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import os
from zoneinfo import ZoneInfo


def patient_dashboard(practice_id: str, *, connection: Callable, hash_value: Callable[[str], str]) -> dict:
    """Only explicit practice records/shares; never enumerate the portal patient table."""
    from app.core.ecw_card_refresh import FRESH_HOURS

    with connection() as db:
        patients = db.execute("SELECT * FROM staff_patients WHERE practice_id=%s", (practice_id,)).fetchall()
        pending_cleanup = db.execute("SELECT count(*) AS count FROM staff_deletions WHERE practice_id=%s AND object_keys <> '[]'::jsonb", (practice_id,)).fetchone()["count"]
        intakes = db.execute("""SELECT id,patient_id,auto_patient_id,expected_patient_id,source_portal_patient_id,fields,status,source,created_at,updated_at,
            jsonb_array_length(documents)>0 AS has_card FROM staff_intakes WHERE practice_id=%s ORDER BY updated_at DESC,id DESC""", (practice_id,)).fetchall()
        scans = db.execute("""SELECT ecw_patient_id,checked_at,jsonb_array_length(cards)>0 AS has_cards
            FROM staff_ecw_card_refresh WHERE practice_id=%s""", (practice_id,)).fetchall()
        automation_rows = db.execute("""SELECT patient_id,encounter_id,service_date,state,amount_cents,reason_code
            FROM staff_ecw_automation_visits WHERE practice_id=%s AND service_date >= %s
            ORDER BY patient_id,service_date,updated_at DESC""",
            (practice_id, datetime.now(ZoneInfo(os.getenv('COMMERCIAL_PRACTICE_TIMEZONE', 'America/New_York'))).date().isoformat())).fetchall()
    scan_by_patient = {row["ecw_patient_id"]: row for row in scans}
    automation_by_patient = {}
    for row in automation_rows:
        if row['patient_id']:
            automation_by_patient.setdefault(row['patient_id'], []).append(
                {key: row[key] for key in ('encounter_id', 'service_date', 'state', 'amount_cents', 'reason_code')})
    fresh_since = datetime.now(timezone.utc) - timedelta(hours=FRESH_HOURS)
    patient_map = {row["id"]: row for row in patients}
    def matches_snapshot(row, patient_id):
        return all(str(patient_map[patient_id][name]).strip().casefold() == str(row["fields"].get(name, "")).strip().casefold() for name in ("given_name", "family_name", "birth_date"))
    # Explicit shared portal IDs connect a patient's intake history; names/email never do.
    portal_for_patient = {}
    for row in intakes:
        if row["source_portal_patient_id"]:
            for key in ("patient_id", "auto_patient_id"):
                if row[key] in patient_map and matches_snapshot(row, row[key]):
                    portal_for_patient.setdefault(row[key], row["source_portal_patient_id"])
    groups = {}
    def group(key):
        return groups.setdefault(key, {"records": {}, "intakes": []})
    for patient in patients:
        portal = portal_for_patient.get(patient["id"])
        group("portal:" + portal if portal else patient["id"])["records"][patient["id"]] = patient
    for intake in intakes:
        patient_id = intake["patient_id"] if intake["patient_id"] in patient_map else None
        if not patient_id and intake["source"] == "patient_upload" and intake["expected_patient_id"] in patient_map:
            patient_id = intake["expected_patient_id"]
        if not patient_id and intake["auto_patient_id"] in patient_map and matches_snapshot(intake, intake["auto_patient_id"]):
            patient_id = intake["auto_patient_id"]
        portal = portal_for_patient.get(patient_id) or (intake["source_portal_patient_id"] if not patient_id or matches_snapshot(intake, patient_id) else None)
        key = "portal:" + portal if portal else patient_id or "intake:" + intake["id"]
        group(key)["intakes"].append(intake)
    rows, counts = [], {"all": 0, "accounts_with_cards": 0, "accounts_without_cards": 0, "card_only": 0, "other": 0}
    for key, value in groups.items():
        history = value["intakes"]
        records = list(value["records"].values())
        records.sort(key=lambda item: (item["identity_status"] != "confirmed", item["created_at"]))
        patient = records[0] if records else {}
        latest = history[0] if history else {}
        fields = latest.get("fields", {})
        has_card = any(item["has_card"] for item in history)
        scan = scan_by_patient.get(patient.get("ecw_patient_id")) if patient.get("identity_status") == "confirmed" else None
        fresh_scan = bool(scan and scan["checked_at"] and scan["checked_at"] > fresh_since)
        if has_card:
            card_status = "received"
        elif fresh_scan:
            card_status = "available" if scan["has_cards"] else "missing"
        elif patient.get("identity_status") == "confirmed" and patient.get("ecw_patient_id"):
            card_status = "not_checked"
        else:
            card_status = "missing"
        account = "portal" if key.startswith("portal:") else "automatic" if any(item["source"] == "patient_upload" for item in history) or patient.get("identity_status") == "unverified" or not patient else "clinic"
        bucket = "accounts_with_cards" if account == "portal" and has_card else "accounts_without_cards" if account == "portal" else "card_only" if has_card else "other"
        cache_linked = patient.get("identity_status") == "confirmed" and bool(patient.get("ecw_patient_id")) and patient.get("ecw_visit_cache_patient_id") == patient.get("ecw_patient_id")
        counts["all"] += 1; counts[bucket] += 1
        public_id = "portal:" + hash_value(practice_id + ":" + key)[:24] if key.startswith("portal:") else key
        rows.append({"id": public_id, "clinic_patient_id": patient.get("id"), "identity_status": patient.get("identity_status", "unverified"),
            **{name: patient.get(name) or fields.get(name) or "" for name in ("given_name", "family_name", "birth_date")},
            "email": patient.get("email") or next((item["fields"].get("email") for item in history if item["fields"].get("email")), None),
            "ecw_account_number": patient.get("ecw_account_number"),
            "ecw_link_source": patient.get('ecw_link_source'),
            "next_day_processing": automation_by_patient.get(patient.get('id'), []),
            "ecw_linked": patient.get("identity_status") == "confirmed" and bool(patient.get("ecw_patient_id")),
            "ecw_visit_cache": patient.get("ecw_visit_cache") if cache_linked else None,
            "ecw_visit_cached_at": patient.get("ecw_visit_cached_at") if cache_linked else None,
            "account_status": account, "card_status": card_status, "latest_intake_id": latest.get("id"),
            "intake_ids": [item["id"] for item in history], "intake_count": len(history),
            "updated_at": latest.get("updated_at") or patient["created_at"],
            "intakes": [{name: item[name] for name in ("id", "status", "created_at", "updated_at", "source")} for item in history]})
    rows.sort(key=lambda item: (item["updated_at"], item["id"]), reverse=True)
    return {"patients": rows, "counts": counts, "pending_file_cleanup": pending_cleanup}
