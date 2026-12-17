"""Persist short-lived pre-booking continuation state on the one-use upload link."""

from __future__ import annotations

from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from app.core import intake_links_store


def ready(link_id: str | None = None) -> list[dict]:
    with intake_links_store._connection() as db:
        return db.execute("""SELECT l.id, l.practice_id, l.intake_id, l.prebooking_resume,
                    s.id AS staff_id, s.practice_name, s.role
            FROM insurance_upload_links l JOIN staff_members s ON s.id = l.created_by
               AND s.practice_id = l.practice_id AND s.disabled_at IS NULL
            WHERE l.status = 'received' AND l.prebooking_resume->>'state' = 'awaiting_card'
              AND CAST(l.expires_at AS timestamptz) > now()
              AND (%s::text IS NULL OR l.id=%s)
            ORDER BY l.submitted_at LIMIT 3""", (link_id, link_id)).fetchall()


def claim(row: dict) -> bool:
    with intake_links_store._connection() as db:
        return bool(db.execute("""UPDATE insurance_upload_links SET prebooking_resume=jsonb_build_object('state','checking','started_at',now())
            WHERE id=%s AND practice_id=%s AND status='received'
              AND CAST(expires_at AS timestamptz) > now() AND prebooking_resume->>'state'='awaiting_card'
              AND EXISTS (SELECT 1 FROM staff_members s WHERE s.id = created_by
                          AND s.practice_id = insurance_upload_links.practice_id AND s.disabled_at IS NULL)
            RETURNING id""", (row["id"], row["practice_id"])).fetchone())


def finish(row: dict, expected: str, state: str, result: dict | None = None) -> None:
    with intake_links_store._connection() as db:
        db.execute("""UPDATE insurance_upload_links SET prebooking_resume=%s
            WHERE id=%s AND practice_id=%s AND prebooking_resume->>'state'=%s""",
            (Jsonb({"state": state, "result": result}), row["id"], row["practice_id"], expected))


def status(row: dict) -> dict | None:
    job = row["prebooking_resume"]
    if not job:
        return None
    if datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
        return {"state": "expired", "result": None}
    if job["state"] == "checking" and job.get("started_at"):
        elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(job["started_at"])
        if elapsed.total_seconds() >= 180:
            return {"state": "review_submission", "result": None}
    return {"state": job["state"], "result": job.get("result")}


def expire() -> None:
    with intake_links_store._connection() as db:
        db.execute("""UPDATE insurance_upload_links SET prebooking_resume=NULL
            WHERE prebooking_resume IS NOT NULL AND CAST(expires_at AS timestamptz) <= now()""")
