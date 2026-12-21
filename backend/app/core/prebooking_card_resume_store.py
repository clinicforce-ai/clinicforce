"""Persist short-lived pre-booking continuation state on the one-use upload link."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from psycopg.types.json import Jsonb

from app.core import intake_links_store

RECLAIM_AFTER_SECONDS = 180
MAX_CLAIMS = 3


def ready(link_id: str | None = None, *, allow_reclaim: bool = False) -> list[dict]:
    with intake_links_store._connection() as db:
        return db.execute("""SELECT l.id, l.practice_id, l.intake_id, l.prebooking_resume,
                    s.id AS staff_id, s.practice_name, s.role
            FROM insurance_upload_links l JOIN staff_members s ON s.id = l.created_by
               AND s.practice_id = l.practice_id AND s.disabled_at IS NULL
            WHERE l.status = 'received' AND CAST(l.expires_at AS timestamptz) > now()
              AND (l.prebooking_resume->>'state' = 'awaiting_card' OR
                   (%s AND l.prebooking_resume->>'state' = 'checking'
                    AND jsonb_typeof(l.prebooking_resume->'request') = 'object'
                    AND l.prebooking_resume->>'recovery_job_id' IS NULL
                    AND COALESCE((l.prebooking_resume->>'attempts')::int,0)<%s
                    AND (l.prebooking_resume->>'started_at')::timestamptz<=now()-make_interval(secs=>%s)))
              AND (%s::text IS NULL OR l.id=%s)
            ORDER BY l.submitted_at LIMIT 3""", (allow_reclaim, MAX_CLAIMS, RECLAIM_AFTER_SECONDS, link_id, link_id)).fetchall()


def claim(row: dict, *, durable: bool = False) -> bool:
    token = str(uuid4())
    with intake_links_store._connection() as db:
        claimed = db.execute("""UPDATE insurance_upload_links SET prebooking_resume=CASE WHEN %s
                THEN prebooking_resume || jsonb_build_object('state','checking','started_at',now(),
                    'claim_token',%s::text,'attempts',COALESCE((prebooking_resume->>'attempts')::int,0)+1)
                ELSE jsonb_build_object('state','checking','started_at',now()) END
            WHERE id=%s AND practice_id=%s AND status='received' AND CAST(expires_at AS timestamptz) > now()
              AND (prebooking_resume->>'state'='awaiting_card' OR (%s AND prebooking_resume->>'state'='checking'
                   AND jsonb_typeof(prebooking_resume->'request')='object' AND prebooking_resume->>'recovery_job_id' IS NULL
                   AND COALESCE((prebooking_resume->>'attempts')::int,0)<%s
                   AND (prebooking_resume->>'started_at')::timestamptz<=now()-make_interval(secs=>%s)))
              AND EXISTS (SELECT 1 FROM staff_members s WHERE s.id = created_by
                          AND s.practice_id = insurance_upload_links.practice_id AND s.disabled_at IS NULL)
            RETURNING prebooking_resume""", (durable, token, row['id'], row['practice_id'], durable, MAX_CLAIMS, RECLAIM_AFTER_SECONDS)).fetchone()
        if claimed and durable:
            row['prebooking_resume'] = claimed['prebooking_resume']
        return claimed is not None


def finish(row: dict, expected: str, state: str, result: dict | None = None) -> None:
    with intake_links_store._connection() as db:
        # A linked durable job owns completion. An earlier expired claim may
        # neither replace its successor nor erase a pending job reservation.
        claim_token = (row.get('prebooking_resume') or {}).get('claim_token')
        recovery_job_id = row.get('recovery_job_id')
        db.execute("""UPDATE insurance_upload_links SET prebooking_resume=%s
            WHERE id=%s AND practice_id=%s AND prebooking_resume->>'state'=%s
              AND ((%s::text IS NOT NULL AND prebooking_resume->>'recovery_job_id'=%s)
                   OR (%s::text IS NULL AND prebooking_resume->>'recovery_job_id' IS NULL
                       AND prebooking_resume->>'claim_token' IS NOT DISTINCT FROM %s::text))""",
            (Jsonb({'state': state, 'result': result}), row['id'], row['practice_id'], expected,
             recovery_job_id, recovery_job_id, recovery_job_id, claim_token))



def _timestamp(value: str) -> datetime:
    # PostgreSQL JSON timestamps may omit trailing fractional zeroes; Python
    # 3.10's fromisoformat requires three or six fractional digits.
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return datetime.strptime(value, '%Y-%m-%dT%H:%M:%S.%f%z')


def status(row: dict) -> dict | None:
    job = row['prebooking_resume']
    if not job:
        return None
    if _timestamp(row['expires_at']) <= datetime.now(timezone.utc):
        return {'state': 'expired', 'result': None}
    if job['state'] == 'checking' and job.get('recovery_job_id'):
        from app.core import prebooking_recovery_store
        # The link's practice and creating staff member must own the job.
        linked = prebooking_recovery_store.read(job['recovery_job_id'], row['created_by'], False, row['practice_id'])
        if linked:
            return {'state': 'complete', 'result': linked['result']} if linked['state'] == 'complete' else {'state': 'checking', 'result': None}
        return {'state': 'review_submission', 'result': None}
    if job['state'] == 'checking' and job.get('started_at'):
        elapsed = datetime.now(timezone.utc) - _timestamp(job['started_at'])
        if elapsed.total_seconds() >= RECLAIM_AFTER_SECONDS:
            # Only a claim that has never reserved a durable job is recoverable.
            if isinstance(job.get('request'), dict) and job.get('attempts', MAX_CLAIMS) < MAX_CLAIMS:
                return {'state': 'checking', 'result': None}
            return {'state': 'review_submission', 'result': None}
    return {'state': job['state'], 'result': job.get('result')}


def expire() -> None:
    with intake_links_store._connection() as db:
        db.execute("""UPDATE insurance_upload_links SET prebooking_resume=NULL
            WHERE prebooking_resume IS NOT NULL AND CAST(expires_at AS timestamptz) <= now()""")
