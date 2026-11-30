"""Versioned patient consent and bounded IAS audit history."""

from datetime import datetime, timezone
import os

from app.core.patient_store import _connection


NOTICE_VERSION = "2026-11-30"
EVENTS = frozenset({"granted", "revoked", "query_started", "query_completed", "query_failed", "mismatch"})


def available() -> bool:
    from app.core import idme as idme_client
    from app.ingestion import prismanet_ias

    return (
        os.getenv("PRISMANET_IAS_ENABLED", "false").lower() == "true"
        and os.getenv("IDME_ENVIRONMENT", "").lower() == "production"
        and bool(os.getenv("IDME_TEFCA_AUDIENCE", ""))
        and os.getenv("PRISMANET_IAS_NOTICE_URL", "").startswith("https://")
        and idme_client.enabled()
        and prismanet_ias.configured()
    )


def status(patient_id: str) -> dict:
    with _connection() as connection:
        active = connection.execute(
            "SELECT notice_version, granted_at FROM patient_ias_consents WHERE patient_id = %s AND revoked_at IS NULL",
            (patient_id,),
        ).fetchone()
        events = connection.execute(
            "SELECT event, created_at FROM patient_ias_events WHERE patient_id = %s ORDER BY id DESC LIMIT 10",
            (patient_id,),
        ).fetchall()
    return {
        "consented": active is not None,
        "notice_version": active["notice_version"] if active else None,
        "granted_at": active["granted_at"] if active else None,
        "events": [dict(row) for row in events],
    }


def has_active_consent(patient_id: str) -> bool:
    with _connection() as connection:
        return connection.execute(
            "SELECT 1 FROM patient_ias_consents WHERE patient_id = %s AND revoked_at IS NULL AND notice_version = %s",
            (patient_id, NOTICE_VERSION),
        ).fetchone() is not None


def grant(patient_id: str, notice_version: str) -> None:
    if notice_version != NOTICE_VERSION:
        raise ValueError("Current IAS notice must be accepted")
    now = datetime.now(timezone.utc).isoformat()
    with _connection() as connection:
        connection.execute("SELECT patient_id FROM patients WHERE patient_id = %s FOR UPDATE", (patient_id,))
        current = connection.execute(
            "SELECT notice_version FROM patient_ias_consents WHERE patient_id = %s AND revoked_at IS NULL",
            (patient_id,),
        ).fetchone()
        if current and current["notice_version"] == notice_version:
            return
        if current:
            connection.execute(
                "UPDATE patient_ias_consents SET revoked_at = %s WHERE patient_id = %s AND revoked_at IS NULL",
                (now, patient_id),
            )
        connection.execute(
            "INSERT INTO patient_ias_consents (patient_id, notice_version, granted_at) VALUES (%s, %s, %s)",
            (patient_id, notice_version, now),
        )
        connection.execute(
            "INSERT INTO patient_ias_events (patient_id, event, created_at) VALUES (%s, 'granted', %s)",
            (patient_id, now),
        )


def revoke(patient_id: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _connection() as connection:
        connection.execute("SELECT patient_id FROM patients WHERE patient_id = %s FOR UPDATE", (patient_id,))
        result = connection.execute(
            "UPDATE patient_ias_consents SET revoked_at = %s WHERE patient_id = %s AND revoked_at IS NULL",
            (now, patient_id),
        )
        connection.execute("DELETE FROM patient_ias_imports WHERE patient_id = %s", (patient_id,))
        # Existing encrypted snapshots may already contain these imported facts.
        connection.execute(
            "UPDATE shl_manifests SET revoked_at = %s WHERE patient_id = %s AND source IN ('local', 'ecw_compat') AND revoked_at IS NULL",
            (now, patient_id),
        )
        if result.rowcount:
            connection.execute(
                "INSERT INTO patient_ias_events (patient_id, event, created_at) VALUES (%s, 'revoked', %s)",
                (patient_id, now),
            )


def record_event(patient_id: str, event: str) -> None:
    if event not in EVENTS - {"granted", "revoked"}:
        raise ValueError("Invalid IAS event")
    with _connection() as connection:
        connection.execute(
            "INSERT INTO patient_ias_events (patient_id, event, created_at) VALUES (%s, %s, %s)",
            (patient_id, event, datetime.now(timezone.utc).isoformat()),
        )
