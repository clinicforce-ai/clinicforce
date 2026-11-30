"""Patient-bound PRISMANet FHIR imports with responder provenance."""

import json
from datetime import datetime, timezone
from typing import Any

from app.core.patient_store import _connection


def save(patient_id: str, source_hcid: str, bundle: dict[str, Any]) -> None:
    if not source_hcid or len(source_hcid) > 256:
        raise ValueError("Invalid responder HCID")
    serialized = json.dumps(bundle, separators=(",", ":"), ensure_ascii=False)
    if len(serialized.encode("utf-8")) > 10_000_000:
        raise ValueError("Responder bundle exceeds the import limit")
    with _connection() as connection:
        # Serialize import with revocation, which locks this same patient row.
        connection.execute("SELECT patient_id FROM patients WHERE patient_id = %s FOR UPDATE", (patient_id,))
        from app.core.patient_ias import NOTICE_VERSION
        active = connection.execute(
            "SELECT 1 FROM patient_ias_consents WHERE patient_id = %s AND revoked_at IS NULL AND notice_version = %s",
            (patient_id, NOTICE_VERSION),
        ).fetchone()
        if active is None:
            raise PermissionError("IAS consent was revoked")
        connection.execute(
            """INSERT INTO patient_ias_imports
               (patient_id, source_hcid, retrieved_at, fhir_bundle_json)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (patient_id, source_hcid) DO UPDATE SET
               retrieved_at = EXCLUDED.retrieved_at,
               fhir_bundle_json = EXCLUDED.fhir_bundle_json""",
            (patient_id, source_hcid, datetime.now(timezone.utc).isoformat(), serialized),
        )


def list_for_patient(patient_id: str) -> list[dict[str, Any]]:
    with _connection() as connection:
        rows = connection.execute(
            "SELECT id, source_hcid, retrieved_at, fhir_bundle_json FROM patient_ias_imports WHERE patient_id = %s ORDER BY id DESC",
            (patient_id,),
        ).fetchall()
    return [
        {"id": row["id"], "source_hcid": row["source_hcid"], "retrieved_at": row["retrieved_at"],
         "fhir_bundle": json.loads(row["fhir_bundle_json"])}
        for row in rows
    ]


def list_summaries(patient_id: str) -> list[dict[str, Any]]:
    """Read source and time for the status screen without loading clinical JSON."""
    with _connection() as connection:
        rows = connection.execute(
            "SELECT source_hcid, retrieved_at FROM patient_ias_imports WHERE patient_id = %s ORDER BY id DESC",
            (patient_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def purge(patient_id: str, source_hcid: str) -> None:
    with _connection() as connection:
        connection.execute(
            "DELETE FROM patient_ias_imports WHERE patient_id = %s AND source_hcid = %s",
            (patient_id, source_hcid),
        )
