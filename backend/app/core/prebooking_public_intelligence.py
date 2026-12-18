"""Versioned public document extraction cache. Never stores member or clinic data."""
from __future__ import annotations

from psycopg import Error as DatabaseError
from psycopg.types.json import Jsonb

from app.core import patient_store

EXTRACTION_VERSION = 3
PLAN_EXTRACTION_VERSION = 4


def initialize(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS prebooking_public_intelligence (
        source_url TEXT NOT NULL, sha256 TEXT NOT NULL, extraction_version INTEGER NOT NULL,
        pages JSONB NOT NULL, retrieved_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (source_url, sha256, extraction_version)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS prebooking_public_plan_rules (
        plan_id TEXT NOT NULL, benefit_year TEXT NOT NULL, payer TEXT NOT NULL, topic TEXT NOT NULL,
        extraction_version INTEGER NOT NULL, source_digest TEXT NOT NULL, rules JSONB NOT NULL,
        retrieved_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (plan_id, benefit_year, payer, topic, extraction_version, source_digest)
    )""")


def recent(url: str) -> dict | None:
    try:
        with patient_store._connection() as db:
            return db.execute("""SELECT sha256,pages FROM prebooking_public_intelligence
                WHERE source_url=%s AND extraction_version=%s
                AND retrieved_at>=now()-interval '1 day'
                ORDER BY retrieved_at DESC LIMIT 1""", (url, EXTRACTION_VERSION)).fetchone()
    except (DatabaseError, RuntimeError):
        return None


def remember(url: str, digest: str, pages: list) -> None:
    if not pages or sum(len(page or "") for page in pages) > 5_000_000:
        return
    try:
        with patient_store._connection() as db:
            db.execute("""INSERT INTO prebooking_public_intelligence
                (source_url,sha256,extraction_version,pages) VALUES (%s,%s,%s,%s)
                ON CONFLICT (source_url,sha256,extraction_version) DO UPDATE SET retrieved_at=now(),
                pages=(SELECT jsonb_agg(CASE WHEN excluded.pages->position <> 'null'::jsonb
                    THEN excluded.pages->position ELSE prebooking_public_intelligence.pages->position END ORDER BY position)
                    FROM generate_series(0,jsonb_array_length(excluded.pages)-1) AS position)""",
                (url, digest, EXTRACTION_VERSION, Jsonb(pages)))
    except (DatabaseError, RuntimeError):
        # A missing cache is recoverable via the official publisher.
        return


def plan_rules(identifier: str, year: str, payer: str, topic: str) -> dict | None:
    try:
        with patient_store._connection() as db:
            row = db.execute("""SELECT rules FROM prebooking_public_plan_rules
                WHERE plan_id=%s AND benefit_year=%s AND payer=%s AND topic=%s AND extraction_version=%s
                AND retrieved_at>=now()-interval '1 day' ORDER BY retrieved_at DESC LIMIT 1""",
                (identifier, year, payer, topic, PLAN_EXTRACTION_VERSION)).fetchone()
            return row["rules"] if row else None
    except (DatabaseError, RuntimeError):
        return None


def remember_plan(identifier: str, year: str, payer: str, topic: str, result: dict) -> None:
    import hashlib
    import json
    digest = hashlib.sha256(json.dumps(result.get("sources"), sort_keys=True).encode()).hexdigest()
    try:
        with patient_store._connection() as db:
            db.execute("""INSERT INTO prebooking_public_plan_rules
                (plan_id,benefit_year,payer,topic,extraction_version,source_digest,rules)
                VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (plan_id,benefit_year,payer,topic,extraction_version,source_digest) DO UPDATE SET retrieved_at=now()""",
                (identifier, year, payer, topic, PLAN_EXTRACTION_VERSION, digest, Jsonb(result)))
    except (DatabaseError, RuntimeError):
        return
