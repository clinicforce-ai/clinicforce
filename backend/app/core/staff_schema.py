"""Initialize practice-owned staff and intake tables."""
from __future__ import annotations


def initialize(connection) -> None:
    connection.execute("SELECT pg_advisory_xact_lock(%s)", (8_240_715_302,))
    connection.execute("""CREATE TABLE IF NOT EXISTS staff_members (
        id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL,
        practice_id TEXT NOT NULL, practice_name TEXT NOT NULL,
        role TEXT NOT NULL CHECK (role IN ('staff', 'admin', 'developer')), password_hash TEXT NOT NULL,
        disabled_at TEXT, created_at TEXT NOT NULL
    )""")
    connection.execute("ALTER TABLE staff_members DROP CONSTRAINT IF EXISTS staff_members_role_check")
    connection.execute("ALTER TABLE staff_members ADD CONSTRAINT staff_members_role_check CHECK (role IN ('staff', 'admin', 'developer'))")
    connection.execute("""CREATE TABLE IF NOT EXISTS staff_sessions (
        session_hash TEXT PRIMARY KEY, staff_id TEXT NOT NULL REFERENCES staff_members(id),
        created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
        scope TEXT NOT NULL DEFAULT 'staff' CHECK (scope IN ('staff','developer'))
    )""")
    connection.execute("ALTER TABLE staff_sessions ADD COLUMN IF NOT EXISTS scope TEXT NOT NULL DEFAULT 'staff'")
    connection.execute("ALTER TABLE staff_sessions DROP CONSTRAINT IF EXISTS staff_sessions_scope_check")
    connection.execute("ALTER TABLE staff_sessions ADD CONSTRAINT staff_sessions_scope_check CHECK (scope IN ('staff','developer'))")
    connection.execute("""CREATE TABLE IF NOT EXISTS staff_login_attempts (
        key_hash TEXT PRIMARY KEY, attempts INTEGER NOT NULL, window_started TEXT NOT NULL
    )""")
    connection.execute("""CREATE TABLE IF NOT EXISTS staff_patients (
        id TEXT PRIMARY KEY, practice_id TEXT NOT NULL, given_name TEXT NOT NULL,
        family_name TEXT NOT NULL, birth_date TEXT NOT NULL,
        administrative_gender TEXT NOT NULL DEFAULT 'unknown', created_at TEXT NOT NULL
    )""")
    connection.execute("CREATE INDEX IF NOT EXISTS staff_patients_practice_idx ON staff_patients (practice_id, family_name, given_name, birth_date)")
    connection.execute("ALTER TABLE staff_patients ADD COLUMN IF NOT EXISTS email TEXT")
    connection.execute("ALTER TABLE staff_patients ADD COLUMN IF NOT EXISTS identity_status TEXT NOT NULL DEFAULT 'confirmed'")
    connection.execute("ALTER TABLE staff_patients ADD COLUMN IF NOT EXISTS ecw_patient_id TEXT")
    connection.execute("""CREATE INDEX IF NOT EXISTS staff_patients_confirmed_birth_idx
        ON staff_patients (practice_id, birth_date) WHERE identity_status = 'confirmed'""")
    connection.execute("ALTER TABLE staff_patients ADD COLUMN IF NOT EXISTS ecw_link_source TEXT")
    connection.execute("UPDATE staff_patients SET ecw_link_source='staff_confirmed' WHERE ecw_patient_id IS NOT NULL AND identity_status='confirmed' AND ecw_link_source IS NULL")
    connection.execute("ALTER TABLE staff_patients ADD COLUMN IF NOT EXISTS ecw_account_number TEXT")
    connection.execute("ALTER TABLE staff_patients ADD COLUMN IF NOT EXISTS insurance_identities JSONB NOT NULL DEFAULT '{}'")
    connection.execute("ALTER TABLE staff_patients ADD COLUMN IF NOT EXISTS ecw_visit_cache JSONB")
    connection.execute("ALTER TABLE staff_patients ADD COLUMN IF NOT EXISTS ecw_visit_cache_patient_id TEXT")
    connection.execute("ALTER TABLE staff_patients ADD COLUMN IF NOT EXISTS ecw_visit_cached_at TEXT")
    connection.execute("""CREATE TABLE IF NOT EXISTS staff_intakes (
        id TEXT PRIMARY KEY, practice_id TEXT NOT NULL, created_by TEXT NOT NULL REFERENCES staff_members(id),
        patient_id TEXT REFERENCES staff_patients(id), status TEXT NOT NULL,
        fields JSONB NOT NULL DEFAULT '{}', ocr_fields JSONB NOT NULL DEFAULT '{}',
        ocr_evidence JSONB NOT NULL DEFAULT '{}', field_sources JSONB NOT NULL DEFAULT '{}',
        documents JSONB NOT NULL DEFAULT '[]', workflows JSONB NOT NULL DEFAULT '{}',
        events JSONB NOT NULL DEFAULT '[]', warning TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""")
    connection.execute("CREATE INDEX IF NOT EXISTS staff_intakes_practice_idx ON staff_intakes (practice_id, updated_at DESC)")
    from app.core.prebooking_identity_store import initialize_intakes
    initialize_intakes(connection)
    connection.execute("""CREATE TABLE IF NOT EXISTS staff_ecw_card_refresh (
        practice_id TEXT NOT NULL, ecw_patient_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('queued','running','ready','failed')),
        priority INTEGER NOT NULL DEFAULT 0,
        cards JSONB NOT NULL DEFAULT '[]', checked_at TIMESTAMPTZ, finished_at TIMESTAMPTZ,
        updated_at TIMESTAMPTZ NOT NULL, lease_until TIMESTAMPTZ,
        retry_count INTEGER NOT NULL DEFAULT 0, retry_at TIMESTAMPTZ,
        PRIMARY KEY (practice_id,ecw_patient_id)
    )""")
    connection.execute("ALTER TABLE staff_ecw_card_refresh ADD COLUMN IF NOT EXISTS retry_count INTEGER NOT NULL DEFAULT 0")
    connection.execute("ALTER TABLE staff_ecw_card_refresh ADD COLUMN IF NOT EXISTS retry_at TIMESTAMPTZ")
    connection.execute("CREATE INDEX IF NOT EXISTS staff_ecw_card_refresh_queue_idx ON staff_ecw_card_refresh (status, priority DESC, updated_at)")
    connection.execute("CREATE INDEX IF NOT EXISTS staff_ecw_card_refresh_finished_idx ON staff_ecw_card_refresh (finished_at DESC) WHERE finished_at IS NOT NULL")
    connection.execute("ALTER TABLE staff_intakes ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'insurance_card'")
    connection.execute("ALTER TABLE staff_intakes ADD COLUMN IF NOT EXISTS source_portal_patient_id TEXT")
    connection.execute("ALTER TABLE staff_intakes ALTER COLUMN created_by DROP NOT NULL")
    connection.execute("ALTER TABLE staff_intakes ADD COLUMN IF NOT EXISTS upload_link_id TEXT")
    connection.execute("ALTER TABLE staff_intakes ADD COLUMN IF NOT EXISTS expected_patient_id TEXT REFERENCES staff_patients(id)")
    connection.execute("ALTER TABLE staff_intakes ADD COLUMN IF NOT EXISTS auto_patient_id TEXT REFERENCES staff_patients(id)")
    connection.execute("""CREATE TABLE IF NOT EXISTS staff_ecw_automation_visits (
        practice_id TEXT NOT NULL, ecw_issuer TEXT NOT NULL,
        encounter_id TEXT NOT NULL, ecw_patient_id TEXT NOT NULL,
        patient_id TEXT REFERENCES staff_patients(id), intake_id TEXT REFERENCES staff_intakes(id),
        service_date TEXT NOT NULL, start_at TEXT NOT NULL,
        state TEXT NOT NULL, case_id TEXT, amount_cents INTEGER,
        reason_code TEXT, updated_at TEXT NOT NULL,
        PRIMARY KEY (practice_id, ecw_issuer, encounter_id)
    )""")
    connection.execute("CREATE INDEX IF NOT EXISTS staff_ecw_automation_visits_date_idx ON staff_ecw_automation_visits (practice_id,service_date,state)")
    connection.execute("""UPDATE staff_intakes AS i SET
        patient_id=p.id, auto_patient_id=p.id, status='ready', warning=NULL,
        source_portal_patient_id=NULL,
        fields=i.fields || jsonb_build_object('given_name',p.given_name,'family_name',p.family_name,'birth_date',p.birth_date),
        field_sources=i.field_sources || '{"given_name":"clinic_record","family_name":"clinic_record","birth_date":"clinic_record"}'::jsonb
        FROM staff_patients AS p
        WHERE i.source='patient_upload' AND i.patient_id IS NULL AND i.expected_patient_id=p.id
          AND i.practice_id=p.practice_id AND jsonb_array_length(i.documents)>0""")
    connection.execute("""CREATE TABLE IF NOT EXISTS staff_library (
        id TEXT PRIMARY KEY, practice_id TEXT NOT NULL, kind TEXT NOT NULL,
        label TEXT NOT NULL, payer TEXT NOT NULL, filename TEXT NOT NULL,
        content_type TEXT NOT NULL, object_key TEXT NOT NULL, created_at TEXT NOT NULL,
        effective_from TEXT, effective_to TEXT, created_by TEXT NOT NULL REFERENCES staff_members(id)
    )""")
    connection.execute("ALTER TABLE staff_library ADD COLUMN IF NOT EXISTS sha256 TEXT")
    connection.execute("ALTER TABLE staff_library ADD COLUMN IF NOT EXISTS extraction JSONB")
    connection.execute("""CREATE TABLE IF NOT EXISTS staff_deletions (
        practice_id TEXT NOT NULL, kind TEXT NOT NULL, record_id TEXT NOT NULL,
        intake_id TEXT, actor_id TEXT NOT NULL, created_at TEXT NOT NULL,
        object_keys JSONB NOT NULL DEFAULT '[]',
        PRIMARY KEY (practice_id,kind,record_id)
    )""")
    connection.commit()
