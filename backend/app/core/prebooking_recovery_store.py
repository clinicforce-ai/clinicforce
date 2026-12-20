"""Short-lived pre-booking recovery state and Stedi transaction receipts."""

from __future__ import annotations

from uuid import uuid4

from psycopg.types.json import Jsonb

from app.core import patient_store

LEASE_SECONDS = 190
RETENTION_HOURS = 24


def initialize(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS prebooking_recovery_jobs (
        id TEXT PRIMARY KEY, practice_id TEXT NOT NULL, owner_id TEXT NOT NULL, portal BOOLEAN NOT NULL,
        fingerprint TEXT NOT NULL, inputs JSONB NOT NULL, actor JSONB NOT NULL,
        state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 1,
        lease_until TIMESTAMPTZ NOT NULL DEFAULT now(), result JSONB,
        expires_at TIMESTAMPTZ NOT NULL
    )""")
    db.execute("ALTER TABLE prebooking_recovery_jobs ADD COLUMN IF NOT EXISTS checkpoint JSONB NOT NULL DEFAULT '{}'")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS prebooking_recovery_active
        ON prebooking_recovery_jobs (practice_id, owner_id, portal, fingerprint) WHERE state='running'""")
    db.execute("""CREATE INDEX IF NOT EXISTS prebooking_recovery_lease
        ON prebooking_recovery_jobs (lease_until) WHERE state='running'""")
    db.execute("""CREATE TABLE IF NOT EXISTS prebooking_recovery_transactions (
        job_id TEXT NOT NULL REFERENCES prebooking_recovery_jobs(id) ON DELETE CASCADE,
        fingerprint TEXT NOT NULL, reply JSONB, PRIMARY KEY (job_id,fingerprint)
    )""")


def reserve(inputs: dict, actor: dict, fingerprint: str) -> tuple[dict, bool]:
    owner = (actor["practice_id"], actor["id"], bool(actor.get("patient_self_service")), fingerprint)
    actor_fields = {key: actor.get(key) for key in ("id", "practice_id", "practice_name",
                    "role", "patient_self_service", "origin_ip_chain", "prebooking_verified_card", "prebooking_resume_link", "audit_request_id")}
    with patient_store._connection() as db:
        # Serialize reservations of one scoped request, including the transition to complete.
        db.execute("SELECT pg_advisory_xact_lock(hashtext(%s),hashtext(%s))",
                   (actor["practice_id"], actor["id"]))
        existing = db.execute("""SELECT id,state FROM prebooking_recovery_jobs WHERE
            practice_id=%s AND owner_id=%s AND portal=%s AND fingerprint=%s AND state='running'""", owner).fetchone()
        if existing:
            return existing, False
        row = db.execute("""INSERT INTO prebooking_recovery_jobs
            (id,practice_id,owner_id,portal,fingerprint,inputs,actor,state,lease_until,expires_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,'running',now()+make_interval(secs=>%s),now()+make_interval(hours=>%s))
            RETURNING id,attempts,inputs,actor,checkpoint""",
            (str(uuid4()), *owner, Jsonb(inputs), Jsonb(actor_fields), LEASE_SECONDS, RETENTION_HOURS)).fetchone()
        return row, True


def claim() -> dict | None:
    with patient_store._connection() as db:
        return db.execute("""UPDATE prebooking_recovery_jobs j
            SET attempts=j.attempts+1, lease_until=now()+make_interval(secs=>%s)
            WHERE id=(SELECT id FROM prebooking_recovery_jobs
                WHERE state='running' AND lease_until<=now() AND expires_at>now()
                ORDER BY lease_until LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING id,attempts,inputs,actor,checkpoint""", (LEASE_SECONDS,)).fetchone()


def finish(job: dict, result: dict) -> None:
    with patient_store._connection() as db:
        db.execute("""UPDATE prebooking_recovery_jobs
            SET state='complete',result=%s,inputs='{}',actor='{}',checkpoint=%s
            WHERE id=%s AND attempts=%s AND state='running'""",
            (Jsonb(result), Jsonb({"payer_answer_scope": job["payer_answer_scope"]} if job.get("payer_answer_scope") else {}),
             job["id"], job["attempts"]))
        db.execute("""DELETE FROM prebooking_recovery_transactions WHERE job_id=%s
            AND EXISTS (SELECT 1 FROM prebooking_recovery_jobs WHERE id=%s AND state='complete')""",
            (job["id"], job["id"]))


def checkpoint(job_id: str, attempt: int, state: dict) -> bool:
    """Save private request-local evidence under the current worker lease."""
    with patient_store._connection() as db:
        return db.execute("""UPDATE prebooking_recovery_jobs SET checkpoint=%s
            WHERE id=%s AND attempts=%s AND state='running'""",
            (Jsonb(state), job_id, attempt)).rowcount == 1


def defer(job: dict, result: dict, *, allow_restart: bool = False) -> bool:
    """Release recoverable work; explicit transient failures can restart from frozen inputs and the journal."""
    with patient_store._connection() as db:
        return db.execute("""UPDATE prebooking_recovery_jobs SET result=%s,lease_until=now()
            WHERE id=%s AND attempts=%s AND state='running' AND (checkpoint<>'{}'::jsonb OR %s)""",
            (Jsonb(result), job["id"], job["attempts"], allow_restart)).rowcount == 1


def read(job_id: str, owner: str, portal: bool, practice: str | None = None) -> dict | None:
    with patient_store._connection() as db:
        return db.execute("""SELECT state,result,checkpoint->>'phase' AS phase FROM prebooking_recovery_jobs
            WHERE id=%s AND owner_id=%s AND portal=%s AND (%s::text IS NULL OR practice_id=%s) AND expires_at>now()""",
            (job_id, owner, portal, practice, practice)).fetchone()


def confirm_insurance(job_id: str, owner: str, practice: str, checklist: dict) -> bool:
    """Record the checklist on one completed, unexpired staff estimate."""
    with patient_store._connection() as db:
        return db.execute("""UPDATE prebooking_recovery_jobs
            SET result=jsonb_set(jsonb_set(result, '{medicare_scheduling,status}', '"verified"'::jsonb),
                                 '{medicare_scheduling,confirmation}', %s)
            WHERE id=%s AND owner_id=%s AND practice_id=%s AND NOT portal AND expires_at>now()
              AND state='complete' AND result #>> '{medicare_scheduling,status}'='verification_required'
              AND result #>> '{medicare_scheduling,confirmation_token}'=id
              AND result #>> '{medicare_scheduling,medicare_advantage,network_status}' IS DISTINCT FROM 'out_of_network'
              AND result #>> '{medicare_scheduling,medicare_secondary,primary_network_status}' IS DISTINCT FROM 'out_of_network'
            """, (Jsonb(checklist), job_id, owner, practice)).rowcount == 1


def begin_transaction(job_id: str, fingerprint: str) -> tuple[bool, dict | None]:
    with patient_store._connection() as db:
        new = db.execute("""INSERT INTO prebooking_recovery_transactions(job_id,fingerprint,reply)
            VALUES (%s,%s,jsonb_build_object('submission_state','uncertain','_reserved_at',now()))
            ON CONFLICT DO NOTHING RETURNING reply""", (job_id, fingerprint)).fetchone()
        if new:
            return True, new["reply"]
        row = db.execute("""SELECT reply FROM prebooking_recovery_transactions WHERE job_id=%s AND fingerprint=%s""",
                         (job_id, fingerprint)).fetchone()
        return False, row["reply"] if row else None


def finish_transaction(job_id: str, fingerprint: str, reply: dict) -> None:
    with patient_store._connection() as db:
        db.execute("""UPDATE prebooking_recovery_transactions SET reply=%s
            WHERE job_id=%s AND fingerprint=%s""", (Jsonb(reply), job_id, fingerprint))


def expire() -> None:
    with patient_store._connection() as db:
        db.execute("""DELETE FROM prebooking_recovery_jobs WHERE expires_at <= now()""")


def authorized_actor(actor: dict) -> dict | None:
    """Use the current staff authorization before resuming a lost ECS task."""
    with patient_store._connection() as db:
        if actor.get("patient_self_service"):
            patient = db.execute("SELECT 1 FROM patients WHERE patient_id=%s", (actor["id"],)).fetchone()
            return actor if patient else None
        staff = db.execute("""SELECT role,practice_name FROM staff_members WHERE id=%s
            AND practice_id=%s AND disabled_at IS NULL AND role IN ('staff','admin')""",
            (actor["id"], actor["practice_id"])).fetchone()
        return {**actor, **staff} if staff else None


def record_payer_answers(job_id: str, owner: str, practice: str, receipt: dict, recalculate) -> dict | None:
    """Apply confirmed values once. An identical retry returns the saved result."""
    with patient_store._connection() as db:
        row = db.execute("""SELECT result,checkpoint FROM prebooking_recovery_jobs
            WHERE id=%s AND owner_id=%s AND practice_id=%s AND NOT portal AND expires_at>now()
            AND state='complete' FOR UPDATE""", (job_id, owner, practice)).fetchone()
        if not row:
            return None
        result, checkpoint = row["result"] or {}, row["checkpoint"] or {}
        prior = checkpoint.get("payer_answer_receipt")
        if prior:
            return result if all(prior.get(field) == receipt[field] for field in ("reference", "answers")) else None
        if not (scope := checkpoint.get("payer_answer_scope")):
            return None
        if (result.get("payer_answer_verification") or {}).get("verification_token") != job_id:
            return None
        updated = recalculate(result, scope)
        db.execute("""UPDATE prebooking_recovery_jobs SET result=%s,checkpoint=%s WHERE id=%s""",
                   (Jsonb(updated), Jsonb({"payer_answer_receipt": receipt}), job_id))
        return updated
