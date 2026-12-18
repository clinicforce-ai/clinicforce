"""Durable public-rate research work, separate from patient recovery state."""
from __future__ import annotations

from psycopg.types.json import Jsonb
from app.core import patient_store


def initialize(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS prebooking_public_rate_jobs (
        fingerprint TEXT PRIMARY KEY, query JSONB NOT NULL, state TEXT NOT NULL,
        lease_until TIMESTAMPTZ NOT NULL DEFAULT now(), attempts INTEGER NOT NULL DEFAULT 0,
        result JSONB, updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS prebooking_public_rate_jobs_pending
        ON prebooking_public_rate_jobs(lease_until) WHERE state='pending'""")


def enqueue(key: str, query: dict) -> dict:
    with patient_store._connection() as db:
        db.execute("""INSERT INTO prebooking_public_rate_jobs(fingerprint,query,state)
            VALUES (%s,%s,'pending') ON CONFLICT(fingerprint) DO NOTHING""", (key, Jsonb(query)))
        return db.execute("SELECT state,result FROM prebooking_public_rate_jobs WHERE fingerprint=%s", (key,)).fetchone()


def claim() -> dict | None:
    with patient_store._connection() as db:
        db.execute("""UPDATE prebooking_public_rate_jobs SET state='complete', result=%s, updated_at=now()
            WHERE state='pending' AND attempts>=2 AND lease_until<=now()""", (Jsonb({"status": "public_rate_worker_interrupted"}),))
        return db.execute("""UPDATE prebooking_public_rate_jobs SET attempts=attempts+1, lease_until=now()+interval '5 minutes'
            WHERE fingerprint=(SELECT fingerprint FROM prebooking_public_rate_jobs
                WHERE state='pending' AND lease_until<=now() AND attempts<2
                ORDER BY lease_until LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING fingerprint,query,attempts""").fetchone()


def finish(job: dict, result: dict) -> None:
    with patient_store._connection() as db:
        db.execute("""UPDATE prebooking_public_rate_jobs SET state='complete',result=%s,updated_at=now()
            WHERE fingerprint=%s AND attempts=%s""", (Jsonb(result), job["fingerprint"], job["attempts"]))


def matching(payer_id: str, product: str, npi: str, tin: str, pos: str, day: str, plan_ids: list[str]) -> list[dict]:
    from app.insurance.prebooking_public_rates import SCHEMA_VERSION
    with patient_store._connection() as db:
        return db.execute("""SELECT result FROM prebooking_public_rate_jobs WHERE state='complete'
            AND query->>'payer'=%s AND query->>'product'=%s AND query->>'npi'=%s AND query->>'tin'=%s
            AND query->>'pos'=%s AND query->>'day'=%s AND query->'plan_ids'=%s
            AND query->>'network'='in_network' AND query->>'version'=%s AND result->>'status'='complete' AND updated_at>=now()-interval '7 days'""",
            (payer_id, product, npi, tin, pos, day, Jsonb(plan_ids), str(SCHEMA_VERSION))).fetchall()
