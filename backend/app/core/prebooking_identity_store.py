"""Index existing practice-owned records for exact prospective identity lookup."""

from __future__ import annotations

from psycopg.types.json import Jsonb

from app.core import patient_store

MAX_CANDIDATES = 12
_LEGACY_CASE_PAIRS = (
    ("previsit_context,inputs,coverage,member_id", "previsit_context,inputs,coverage,patient_birth_date"),
    ("previsit_context,result,insurance_details,member_id", "previsit_context,result,insurance_details,subscriber_birth_date"),
    ("intake,fields,member_id", "intake,fields,birth_date"),
)
_CASE_PAIRS = (*_LEGACY_CASE_PAIRS,
    ("previsit_context,result,insurance_details,member_id", "previsit_context,result,insurance_details,patient_birth_date"),
)


def member_expression(column: str) -> str:
    return f"regexp_replace(lower({column}), '[^a-z0-9]', '', 'g')"


def _case_pair(member: str, dob: str) -> tuple[str, str]:
    return member_expression(f"workflow_json::jsonb #>> '{{{member}}}'"), f"workflow_json::jsonb #>> '{{{dob}}}'"


_RAW_CASE = "workflow_json::jsonb ? 'previsit_raw_sha256' AND workflow_json::jsonb ? 'previsit_raw_object_key'"


def initialize(connection) -> None:
    connection.execute("""CREATE TABLE IF NOT EXISTS prebooking_policy_identities (
        practice_id TEXT NOT NULL, policy_key TEXT NOT NULL, identity_key TEXT NOT NULL,
        demographics JSONB NOT NULL, expires_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (practice_id, policy_key, identity_key)
    )""")
    connection.execute("""CREATE INDEX IF NOT EXISTS prebooking_policy_identities_expiry_idx
        ON prebooking_policy_identities (practice_id, expires_at)""")
    # Expression indexes backfill old cases and track future saved 271s without duplicating names or raw responses.
    for index, paths in enumerate(_CASE_PAIRS, start=1):
        member, dob = _case_pair(*paths)
        connection.execute(f"""CREATE INDEX IF NOT EXISTS prebooking_raw_identity_{index}_idx
            ON insurance_cases (practice_id, ({member}), ({dob})) WHERE {_RAW_CASE}""")


    member, dob = _case_pair(*_CASE_PAIRS[0])
    connection.execute(f"""CREATE INDEX IF NOT EXISTS prebooking_financial_scope_idx
        ON insurance_cases (practice_id, ({member}), ({dob}),
            ((workflow_json::jsonb #>> '{{previsit_context,inputs,service_date}}')))
        WHERE workflow_json::jsonb ? 'visit_review' AND expires_at IS NULL""")


def financial_cases(practice_id: str, member_id: str, birth_date: str, day: str) -> list[dict]:
    member, dob = _case_pair(*_CASE_PAIRS[0])
    with patient_store._connection() as db:
        db.execute("SET LOCAL statement_timeout = '1500ms'")
        rows = db.execute(f"""SELECT workflow_json::jsonb->'previsit_context' AS visit,
            workflow_json::jsonb->'visit_review' AS review FROM insurance_cases
            WHERE practice_id = %s AND expires_at IS NULL AND workflow_json::jsonb ? 'visit_review'
                AND {member} = %s AND {dob} = %s
                AND workflow_json::jsonb #>> '{{previsit_context,inputs,service_date}}' = %s
            LIMIT 5""", (practice_id, member_id, birth_date, day)).fetchall()
    return rows if len(rows) < 5 else []


def initialize_intakes(connection) -> None:
    for column in ("fields", "ocr_fields"):
        member = member_expression(f"{column}->>'member_id'")
        connection.execute(f"""CREATE INDEX IF NOT EXISTS prebooking_{column}_member_idx
            ON staff_intakes (practice_id, ({member})) WHERE {column} ? 'member_id'""")


def historical_responses(practices: list[str], member: str, dob: str) -> list[dict]:
    # Give each member/DOB expression its own indexed lookup. An OR across the
    # expressions can choose a practice-wide scan of large legacy workflows.
    queries = [f"""SELECT practice_id, id FROM insurance_cases
                     WHERE practice_id = ANY(%s) AND expires_at IS NULL AND {_RAW_CASE}
                       AND {number} = %s AND {birth} IN (%s, %s)"""
               for number, birth in (_case_pair(*paths) for paths in _CASE_PAIRS)]
    with patient_store._connection() as db:
        db.execute("SET LOCAL statement_timeout = '2500ms'")
        projection = """SELECT matches.practice_id, matches.id,
                   c.workflow_json::jsonb->>'previsit_raw_object_key' AS object_key,
                   c.workflow_json::jsonb->>'previsit_raw_sha256' AS digest,
                   c.workflow_json::jsonb #>> '{previsit_context,source,_patient_id}' AS chart,
                   c.workflow_json::jsonb #>> '{previsit_context,result,payer}' AS payer_label
              FROM matches JOIN insurance_cases c USING (practice_id, id)"""
        rows = db.execute(f"""WITH matches AS ({" UNION ".join(queries)} LIMIT %s) {projection}""",
            (*((practices, member, dob, dob.replace("-", "")) * len(queries)), MAX_CANDIDATES + 1)).fetchall()
        if rows:
            return rows
        # Older cases can omit DOB from their saved metadata. The exact member
        # prefix uses the same indexes. The checksum-verified 271 must supply DOB.
        queries = [f"""SELECT practice_id, id FROM insurance_cases
                     WHERE practice_id = ANY(%s) AND expires_at IS NULL AND {_RAW_CASE}
                       AND {number} = %s AND NULLIF({birth}, '') IS NULL"""
                   for number, birth in (_case_pair(*paths) for paths in _LEGACY_CASE_PAIRS)]
        return db.execute(f"""WITH matches AS ({" UNION ".join(queries)} LIMIT %s) {projection}""",
            (*((practices, member) * len(queries)), MAX_CANDIDATES + 1)).fetchall()



def chart_candidates(practices: list[str], member_id: str, birth_date: str, limit: int) -> list[str]:
    """Find addresses for narrow live reads from confirmed patients and saved eCW visits."""
    from app.insurance.identity import normalized
    scope = (practices, normalized(member_id), birth_date, birth_date.replace("-", ""))
    chart_path = "workflow_json::jsonb #>> '{previsit_context,source,_patient_id}'"
    # Keep the confirmed-patient lookup separate from each indexed saved-case
    # expression. A combined UNION/DISTINCT can scan large legacy workflows and
    # time out before returning an independently available chart locator.
    with patient_store._connection() as db:
        db.execute("SET LOCAL statement_timeout = '1500ms'")
        rows = db.execute("""SELECT DISTINCT ecw_patient_id AS chart FROM staff_patients
            WHERE practice_id = ANY(%s) AND birth_date = %s AND identity_status = 'confirmed'
            AND ecw_patient_id IS NOT NULL AND ecw_patient_id <> '' ORDER BY chart LIMIT %s""",
            (practices, birth_date, limit)).fetchall()
        charts = {row["chart"] for row in rows}
        for member, birth in (_case_pair(*paths) for paths in _CASE_PAIRS):
            if len(charts) >= limit:
                break
            found = db.execute(f"""SELECT DISTINCT {chart_path} AS chart FROM insurance_cases
                WHERE practice_id = ANY(%s) AND expires_at IS NULL AND {_RAW_CASE}
                AND {member} = %s AND {birth} IN (%s, %s)
                AND NULLIF({chart_path}, '') IS NOT NULL ORDER BY chart LIMIT %s""",
                (*scope, limit)).fetchall()
            charts.update(row["chart"] for row in found)
    return sorted(charts)[:limit]


def historical_birth_responses(practices: list[str], dob: str) -> list[dict]:
    """Locate dated, practice-owned raw evidence for a reverse Medicare MBI lookup."""
    queries = [f"""SELECT practice_id, id FROM insurance_cases WHERE practice_id = ANY(%s)
                 AND expires_at IS NULL AND {_RAW_CASE} AND {birth} IN (%s, %s)"""
               for _, birth in (_case_pair(*paths) for paths in _CASE_PAIRS)]
    with patient_store._connection() as db:
        db.execute("SET LOCAL statement_timeout = '2500ms'")
        # As in the member lookup, separate indexed expressions avoid scanning
        # and decoding every large saved workflow before projecting the matches.
        return db.execute(f"""WITH matches AS ({" UNION ".join(queries)} LIMIT %s)
            SELECT matches.practice_id, matches.id,
            workflow_json::jsonb->>'previsit_raw_object_key' AS object_key,
            workflow_json::jsonb->>'previsit_raw_sha256' AS digest,
            workflow_json::jsonb #>> '{{previsit_context,source,_patient_id}}' AS chart,
            workflow_json::jsonb #>> '{{previsit_context,inputs,coverage,member_id}}' AS original_member,
            workflow_json::jsonb #>> '{{previsit_context,inputs,coverage,patient_birth_date}}' AS original_dob,
            workflow_json::jsonb #>> '{{previsit_context,inputs,coverage,patient_first}}' AS original_first,
            workflow_json::jsonb #>> '{{previsit_context,inputs,coverage,patient_last}}' AS original_last,
            workflow_json::jsonb #>> '{{previsit_context,payer_id}}' AS original_payer,
            COALESCE(workflow_json::jsonb #>> '{{previsit_context,result,enrollment,provider_npi}}',
                     workflow_json::jsonb #>> '{{previsit_context,inputs,rendering_provider,npi}}',
                     workflow_json::jsonb #>> '{{previsit_context,source,rendering_provider,npi}}') AS original_provider
            FROM matches JOIN insurance_cases USING (practice_id, id)
            WHERE workflow_json::jsonb #>> '{{previsit,request_state}}' = 'complete'""",
            (*((practices, dob, dob.replace("-", "")) * len(queries)), MAX_CANDIDATES + 1)).fetchall()


def intake_candidates(practices: list[str], member: str, dob: str) -> list[dict]:
    queries = []
    for column in ("fields", "ocr_fields"):
        number = member_expression(f"i.{column}->>'member_id'")
        source = "card_ocr" if column == "ocr_fields" else "patient_fields"
        queries.append(f"""SELECT i.{column} AS fields, p.id, p.given_name, p.family_name, '{source}' AS evidence_source
            FROM staff_intakes i LEFT JOIN staff_patients p
              ON p.practice_id = i.practice_id AND p.id = i.patient_id AND p.identity_status = 'confirmed'
            WHERE i.practice_id = ANY(%s) AND i.{column} ? 'member_id'
              AND {number} = %s AND COALESCE(p.birth_date, i.{column}->>'birth_date') = %s""")
    # Use staff's store here because staff intakes have their own schema initializer.
    from app.core import staff_store

    with staff_store._connection() as db:
        db.execute("SET LOCAL statement_timeout = '2500ms'")
        return db.execute(" UNION ".join(queries) + " LIMIT %s",
                          (practices, member, dob, practices, member, dob, MAX_CANDIDATES + 1)).fetchall()


def recent_identities(keys: list[tuple[str, str]]) -> list[dict]:
    practices, tokens = zip(*keys)
    with patient_store._connection() as db:
        db.execute("SET LOCAL statement_timeout = '2500ms'")
        rows = db.execute("""SELECT demographics FROM prebooking_policy_identities
            WHERE (practice_id, policy_key) IN (SELECT * FROM unnest(%s::text[], %s::text[]))
              AND expires_at > now() LIMIT %s""", (list(practices), list(tokens), MAX_CANDIDATES + 1)).fetchall()
    return [row["demographics"] for row in rows]


def remember_identity(practice_id: str, policy_key: str, identity_key: str, details: dict) -> None:
    with patient_store._connection() as db:
        db.execute("SET LOCAL statement_timeout = '2500ms'")
        db.execute("""INSERT INTO prebooking_policy_identities
            (practice_id, policy_key, identity_key, demographics, expires_at)
            VALUES (%s, %s, %s, %s, now() + INTERVAL '90 days')
            ON CONFLICT (practice_id, policy_key, identity_key) DO UPDATE
            SET demographics = EXCLUDED.demographics, expires_at = EXCLUDED.expires_at""",
            (practice_id, policy_key, identity_key, Jsonb(details)))
        db.execute("""DELETE FROM prebooking_policy_identities WHERE ctid IN (
            SELECT ctid FROM prebooking_policy_identities
            WHERE practice_id = %s AND expires_at <= now() LIMIT 100
            FOR UPDATE SKIP LOCKED)""", (practice_id,))
