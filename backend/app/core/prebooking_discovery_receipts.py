"""Short-lived opaque Stedi discovery IDs keyed by an exact request HMAC."""
from __future__ import annotations

import hmac
import json
import os
import re

from app.core import patient_store


def initialize(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS prebooking_discovery_receipts (
        practice_id TEXT NOT NULL, request_key TEXT NOT NULL, discovery_id TEXT,
        expires_at TIMESTAMPTZ NOT NULL, PRIMARY KEY(practice_id, request_key)
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS prebooking_discovery_receipts_expiry_idx
               ON prebooking_discovery_receipts(expires_at)""")


def scope_key(practice: str, request: dict) -> str | None:
    secret = os.getenv('COMMERCIAL_EVIDENCE_HMAC_KEY', '').strip()
    if not secret or not practice:
        return None
    # Include the complete request, including any dependent, address, provider,
    # demographics, service date and requested service type. Never store PHI.
    scope = ['prebooking_discovery_v1', practice, request]
    return hmac.digest(secret.encode(), json.dumps(scope, sort_keys=True, separators=(',', ':')).encode(), 'sha256').hex()


def valid_id(discovery_id: str | None) -> bool:
    return isinstance(discovery_id, str) and bool(re.fullmatch(r'[A-Za-z0-9-]{1,100}', discovery_id))


def reserve(practice: str, key: str) -> tuple[bool, str | None]:
    with patient_store._connection() as db:
        db.execute("SET LOCAL statement_timeout = '1500ms'")
        row = db.execute("""INSERT INTO prebooking_discovery_receipts(practice_id,request_key,expires_at)
            VALUES (%s,%s,now()+INTERVAL '24 hours')
            ON CONFLICT (practice_id,request_key) DO UPDATE SET discovery_id=NULL,expires_at=EXCLUDED.expires_at
            WHERE prebooking_discovery_receipts.expires_at<=now() RETURNING request_key""", (practice, key)).fetchone()
        if row:
            db.execute("""DELETE FROM prebooking_discovery_receipts WHERE ctid IN (SELECT ctid
                FROM prebooking_discovery_receipts WHERE expires_at<=now() LIMIT 100 FOR UPDATE SKIP LOCKED)""")
            return True, None
        previous = db.execute("""SELECT discovery_id FROM prebooking_discovery_receipts
            WHERE practice_id=%s AND request_key=%s AND expires_at>now()""", (practice, key)).fetchone()
        return False, (previous or {}).get('discovery_id')


def remember(practice: str, key: str, discovery_id: str) -> bool:
    if not valid_id(discovery_id):
        return False
    with patient_store._connection() as db:
        db.execute("SET LOCAL statement_timeout = '1500ms'")
        return db.execute("""UPDATE prebooking_discovery_receipts SET discovery_id=%s
            WHERE practice_id=%s AND request_key=%s AND expires_at>now()
            AND (discovery_id IS NULL OR discovery_id=%s)""",
            (discovery_id, practice, key, discovery_id)).rowcount == 1


def seed_verified(practice: str, request: dict, discovery_id: str, response: dict) -> bool:
    """Trusted receipt import from the originating authorized exact request.

    Callers must have independently retrieved the authenticated same receipt
    under this practice's credential and established the exact request scope.
    A conflicting existing receipt is never overwritten.
    """
    key = scope_key(practice, request)
    if (not key or not valid_id(discovery_id) or response.get('discoveryId') != discovery_id
            or response.get('status') not in {'COMPLETE', 'PENDING', 'ERROR'}):
        return False
    with patient_store._connection() as db:
        db.execute("SET LOCAL statement_timeout = '1500ms'")
        return db.execute("""INSERT INTO prebooking_discovery_receipts(practice_id,request_key,discovery_id,expires_at)
            VALUES (%s,%s,%s,now()+INTERVAL '24 hours')
            ON CONFLICT (practice_id,request_key) DO UPDATE SET discovery_id=EXCLUDED.discovery_id,expires_at=EXCLUDED.expires_at
            WHERE prebooking_discovery_receipts.expires_at<=now() OR prebooking_discovery_receipts.discovery_id IS NULL
                OR prebooking_discovery_receipts.discovery_id=EXCLUDED.discovery_id""", (practice, key, discovery_id)).rowcount == 1
