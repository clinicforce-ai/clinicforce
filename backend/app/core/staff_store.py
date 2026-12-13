"""Practice-owned intake and staff sessions, independent of patient portal accounts."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from threading import Lock
from uuid import uuid4

from passlib.hash import pbkdf2_sha256

from app.core.patient_store import _connection as patient_connection
from app.core.staff_schema import initialize as initialize_staff_schema
from app.core.shl import hash_password, verify_password


SESSION_SECONDS = 12 * 60 * 60
_schema_initialized = False
_schema_lock = Lock()
_bootstrap_initialized = False
_bootstrap_lock = Lock()
_developer_initialized = False
_developer_lock = Lock()
DEVELOPER_USERNAME = "mustankap2@gmail.com"
DEVELOPER_PRACTICE = "__clinicforce_developer__"
STAFF_FIELDS = "id, username, display_name, practice_id, practice_name, role"
_DUMMY_PASSWORD_HASH = hash_password("unused-staff-login-timing-value")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connection():
    global _schema_initialized
    connection = patient_connection()
    try:
        if not _schema_initialized:
            with _schema_lock:
                if not _schema_initialized:
                    initialize_staff_schema(connection)
                    _schema_initialized = True
    except Exception:
        connection.close()
        raise
    return connection


def ensure_bootstrap() -> None:
    """Provision only the explicitly deployed administrator; never reset an existing account."""
    global _bootstrap_initialized
    if _bootstrap_initialized:
        return
    with _bootstrap_lock:
        if _bootstrap_initialized:
            return
        value = os.getenv("STAFF_BOOTSTRAP_CREDENTIALS", "").strip()
        if not value:
            return
        try:
            config = json.loads(value)
            username = str(config["username"]).strip().lower()
            password = config.get("password")
            password_hash = config.get("password_hash")
            practice_id = str(config["practice_id"]).strip()
            practice_name = str(config["practice_name"]).strip()
            display_name = str(config["display_name"]).strip()
            if not username or len(username) > 200 or not all((practice_id, practice_name, display_name)):
                raise ValueError
            if password_hash is not None:
                # Deployment can provision a one-way hash without putting a password
                # in the task definition. Only accept the application's strong scheme.
                if password is not None or not isinstance(password_hash, str) or len(password_hash) > 300:
                    raise ValueError
                parsed = pbkdf2_sha256.from_string(password_hash)
                if not 29_000 <= parsed.rounds <= 2_000_000 or not parsed.checksum or len(parsed.salt) < 16:
                    raise ValueError
            else:
                if not isinstance(password, str) or not 12 <= len(password) <= 256:
                    raise ValueError
                password_hash = hash_password(password)
        except (ValueError, KeyError, TypeError):
            raise RuntimeError("Staff administrator setup is invalid") from None
        with _connection() as connection:
            existing = connection.execute("SELECT id FROM staff_members WHERE username = %s", (username,)).fetchone()
            if not existing:
                connection.execute(
                    """INSERT INTO staff_members (id, username, display_name, practice_id, practice_name, role, password_hash, created_at)
                       VALUES (%s,%s,%s,%s,%s,'admin',%s,%s) ON CONFLICT (username) DO NOTHING""",
                    (str(uuid4()), username, display_name, practice_id, practice_name, password_hash, now()),
                )
        _bootstrap_initialized = True


def ensure_developer_bootstrap() -> None:
    """Provision the one issue reviewer from a deployed one-way password hash."""
    global _developer_initialized
    if _developer_initialized:
        return
    with _developer_lock:
        if _developer_initialized:
            return
        password_hash = os.getenv("DEVELOPER_PASSWORD_HASH", "").strip()
        if not password_hash:
            _developer_initialized = True
            return
        try:
            parsed = pbkdf2_sha256.from_string(password_hash)
            if not 29_000 <= parsed.rounds <= 2_000_000 or not parsed.checksum or len(parsed.salt) < 16:
                raise ValueError
        except ValueError:
            raise RuntimeError("Developer account setup is invalid") from None
        with _connection() as connection:
            row = connection.execute("SELECT role FROM staff_members WHERE username=%s FOR UPDATE",
                                     (DEVELOPER_USERNAME,)).fetchone()
            if not row:
                connection.execute("""INSERT INTO staff_members
                    (id,username,display_name,practice_id,practice_name,role,password_hash,created_at)
                    VALUES (%s,%s,%s,%s,%s,'developer',%s,%s) ON CONFLICT (username) DO NOTHING""",
                    (str(uuid4()), DEVELOPER_USERNAME, "ClinicForce developer",
                     DEVELOPER_PRACTICE, "ClinicForce", password_hash, now()))
        _developer_initialized = True


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def authenticate(username: str, password: str, address: str) -> tuple[dict, str] | None:
    ensure_bootstrap()
    if username.strip().lower() == DEVELOPER_USERNAME:
        ensure_developer_bootstrap()
    moment = datetime.now(timezone.utc)
    cutoff = (moment - timedelta(minutes=15)).isoformat()
    username = username.strip().lower()
    user_key = _hash("staff-login-user:" + username)
    with _connection() as connection:
        connection.execute("DELETE FROM staff_login_attempts WHERE window_started < %s", (cutoff,))
        allowed = True
        for key, limit in ((user_key, 8), (_hash("staff-login-address:" + address), 60)):
            row = connection.execute(
                """INSERT INTO staff_login_attempts (key_hash, attempts, window_started) VALUES (%s,1,%s)
                   ON CONFLICT (key_hash) DO UPDATE SET attempts = staff_login_attempts.attempts + 1
                   RETURNING attempts""", (key, moment.isoformat()),
            ).fetchone()
            allowed = allowed and row["attempts"] <= limit
        row = connection.execute(f"SELECT {STAFF_FIELDS}, password_hash FROM staff_members WHERE username = %s AND disabled_at IS NULL", (username,)).fetchone() if allowed else None
    developer_hash = os.getenv("DEVELOPER_PASSWORD_HASH", "").strip() if username == DEVELOPER_USERNAME else ""
    developer_matches = bool(allowed and row and developer_hash and verify_password(password, developer_hash))
    password_matches = verify_password(password, row["password_hash"] if row else _DUMMY_PASSWORD_HASH) if allowed and not developer_matches else False
    if not row or not (developer_matches or password_matches):
        return None
    staff = {key: value for key, value in row.items() if key != "password_hash"}
    if developer_matches:
        staff = {**staff, "role": "developer"}
    with _connection() as connection:
        connection.execute("DELETE FROM staff_login_attempts WHERE key_hash = %s", (user_key,))
    return staff, create_session(staff, scope="developer" if developer_matches else "staff")


def create_session(staff: dict, scope: str = "staff") -> str:
    """Issue a session after password verification or successful account creation."""
    moment = datetime.now(timezone.utc)
    token = secrets.token_urlsafe(32)
    with _connection() as connection:
        connection.execute("DELETE FROM staff_sessions WHERE expires_at < %s", (moment.isoformat(),))
        connection.execute("INSERT INTO staff_sessions (session_hash, staff_id, created_at, expires_at, scope) VALUES (%s,%s,%s,%s,%s)",
                           (_hash(token), staff["id"], moment.isoformat(), (moment + timedelta(seconds=SESSION_SECONDS)).isoformat(), scope))
    return token


def get_session(token: str) -> dict | None:
    if not token or len(token) > 200:
        return None
    with _connection() as connection:
        row = connection.execute(
            """SELECT m.id,m.username,m.display_name,m.practice_id,m.practice_name,
                CASE WHEN s.scope='developer' THEN 'developer' ELSE m.role END AS role
               FROM staff_sessions s JOIN staff_members m ON m.id = s.staff_id
               WHERE s.session_hash = %s AND s.expires_at > %s AND m.disabled_at IS NULL""", (_hash(token), now()),
        ).fetchone()
    return dict(row) if row else None


def logout(token: str) -> None:
    with _connection() as connection:
        connection.execute("DELETE FROM staff_sessions WHERE session_hash = %s", (_hash(token),))


def create_member(actor: dict, username: str, display_name: str, password: str, role: str) -> dict | None:
    with _connection() as connection:
        row = connection.execute(
            f"""INSERT INTO staff_members (id,username,display_name,practice_id,practice_name,role,password_hash,created_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (username) DO NOTHING RETURNING {STAFF_FIELDS}""",
            (str(uuid4()), username.lower(), display_name, actor["practice_id"], actor["practice_name"], role, hash_password(password), now()),
        ).fetchone()
    return dict(row) if row else None


def _event(action: str, actor: dict | str | None = None) -> dict:
    return {"id": str(uuid4()), "action": action[:100], "created_at": now(),
            "actor_id": actor.get("id") if isinstance(actor, dict) else None,
            "actor": actor.get("display_name", "Clinic staff") if isinstance(actor, dict) else str(actor or "Clinic staff")[:100]}


def create_intake(intake_id: str, staff: dict, documents: list[dict], source: str = "insurance_card", source_portal_patient_id: str | None = None, fields: dict | None = None) -> dict:
    stamp = now()
    event = "eCW patient lookup started" if source == "ecw_lookup" else "QR patient details received" if source == "clinicforce_qr" else "Manual insurance details received" if source == "manual_entry" else "Insurance card received"
    with _connection() as connection:
        row = connection.execute(
            """INSERT INTO staff_intakes (id,practice_id,created_by,status,documents,events,created_at,updated_at,source,source_portal_patient_id,fields,field_sources)
               VALUES (%s,%s,%s,'needs_confirmation',%s::jsonb,%s::jsonb,%s,%s,%s,%s,%s::jsonb,%s::jsonb) RETURNING *""",
            (intake_id, staff["practice_id"], staff["id"], json.dumps(documents), json.dumps([_event(event, staff)]), stamp, stamp,
             source, source_portal_patient_id, json.dumps(fields or {}), json.dumps({key: source for key in fields or {}})),
        ).fetchone()
    return {**dict(row), "patient": None}


def find_ecw_intake(practice_id: str, ecw_patient_id: str) -> dict | None:
    with _connection() as connection:
        row = connection.execute("""SELECT i.id FROM staff_intakes i JOIN staff_patients p ON p.id=i.patient_id AND p.practice_id=i.practice_id
            WHERE i.practice_id=%s AND p.ecw_patient_id=%s ORDER BY i.updated_at DESC LIMIT 1""", (practice_id, ecw_patient_id)).fetchone()
    return get_intake(row['id'], practice_id) if row else None


def confirm_ecw_demographics(intake_id: str, staff: dict, fields: dict) -> None:
    """Apply freshly re-read demographics after explicit staff selection of the same eCW ID."""
    with _connection() as connection:
        intake = connection.execute("SELECT * FROM staff_intakes WHERE id=%s AND practice_id=%s FOR UPDATE",
                                    (intake_id, staff['practice_id'])).fetchone()
        patient = connection.execute("SELECT * FROM staff_patients WHERE id=%s AND practice_id=%s FOR UPDATE",
                                     (intake['patient_id'] if intake else None, staff['practice_id'])).fetchone()
        if not patient or patient['ecw_patient_id'] != fields['ecw_patient_id']:
            raise ValueError('The linked patient changed. Search again and confirm the eCW account.')
        changed = any(str(patient[key]) != str(fields[key]) for key in ('given_name', 'family_name', 'birth_date'))
        source_changed = any(str(intake['fields'].get(key, '')).casefold() != str(fields[key]).casefold()
                             for key in ('given_name', 'family_name', 'birth_date'))
        connection.execute("""UPDATE staff_patients SET given_name=%s,family_name=%s,birth_date=%s,
            ecw_account_number=COALESCE(%s,ecw_account_number),
            insurance_identities=CASE WHEN %s THEN '{}'::jsonb ELSE insurance_identities END
            WHERE id=%s AND practice_id=%s""",
            (fields['given_name'], fields['family_name'], fields['birth_date'], fields.get('ecw_account_number'),
             changed, patient['id'], staff['practice_id']))
        connection.execute("""UPDATE staff_intakes SET fields=fields || %s::jsonb,
            field_sources=field_sources || %s::jsonb, events=events || %s::jsonb,updated_at=%s,
            source_portal_patient_id=CASE WHEN %s THEN NULL ELSE source_portal_patient_id END
            WHERE id=%s AND practice_id=%s""",
            (json.dumps(fields), json.dumps({key: 'ecw_confirmed' for key in fields}),
             json.dumps([_event('eCW patient details confirmed', staff)]), now(), source_changed, intake_id, staff['practice_id']))


def get_patient(patient_id: str, practice_id: str) -> dict | None:
    with _connection() as connection:
        row = connection.execute("SELECT * FROM staff_patients WHERE id = %s AND practice_id = %s", (patient_id, practice_id)).fetchone()
    return dict(row) if row else None


def save_insurance_identity(patient_id: str, practice_id: str, evidence: dict) -> None:
    """Reuse an audited exact policy/person reconciliation across this patient's visits."""
    with _connection() as connection:
        connection.execute("""UPDATE staff_patients SET insurance_identities=insurance_identities || %s::jsonb
                            WHERE id=%s AND practice_id=%s""",
                           (json.dumps({evidence['binding']: evidence}), patient_id, practice_id))


def set_ecw_patient_id(patient_id: str, practice_id: str, ecw_patient_id: str) -> None:
    with _connection() as connection:
        connection.execute(
            "UPDATE staff_patients SET ecw_account_number=CASE WHEN ecw_patient_id=%s THEN ecw_account_number ELSE NULL END,ecw_patient_id=%s WHERE id=%s AND practice_id=%s",
            (ecw_patient_id, ecw_patient_id, patient_id, practice_id),
        )


def get_intake(intake_id: str, practice_id: str) -> dict | None:
    with _connection() as connection:
        row = connection.execute("""SELECT i.*, to_jsonb(p) AS patient, to_jsonb(e) AS expected_patient, to_jsonb(a) AS auto_patient FROM staff_intakes i
            LEFT JOIN staff_patients p ON p.id = i.patient_id AND p.practice_id = i.practice_id
            LEFT JOIN staff_patients e ON e.id = i.expected_patient_id AND e.practice_id = i.practice_id
            LEFT JOIN staff_patients a ON a.id = i.auto_patient_id AND a.practice_id = i.practice_id
            WHERE i.id = %s AND i.practice_id = %s""", (intake_id, practice_id)).fetchone()
    return dict(row) if row else None


def patient_card_intakes(practice_id: str, patient_id: str) -> list[dict]:
    """Include cards sent through a staff-created link for this clinic patient."""
    with _connection() as connection:
        rows = connection.execute("""SELECT id,documents,fields FROM staff_intakes
            WHERE practice_id=%s AND (patient_id=%s OR (source='patient_upload' AND expected_patient_id=%s))
              AND jsonb_array_length(documents)>0
            ORDER BY updated_at DESC""", (practice_id, patient_id, patient_id)).fetchall()
    return [dict(row) for row in rows]


def patient_pending_card_references(practice_id: str, patient_id: str) -> list[dict]:
    """Only a patient-specific upload with matching submitted identity can supply a plan reference."""
    with _connection() as connection:
        rows = connection.execute("""SELECT i.id,i.documents,i.fields FROM staff_intakes i
            JOIN staff_patients p ON p.id=%s AND p.practice_id=i.practice_id
            WHERE i.practice_id=%s AND i.expected_patient_id=p.id AND i.auto_patient_id=p.id
              AND i.patient_id IS NULL AND i.source='patient_upload' AND i.status='needs_confirmation'
              AND lower(trim(i.fields->>'given_name'))=lower(trim(p.given_name))
              AND lower(trim(i.fields->>'family_name'))=lower(trim(p.family_name))
              AND i.fields->>'birth_date'=p.birth_date AND jsonb_array_length(i.documents)>0
            ORDER BY i.updated_at DESC""", (patient_id, practice_id)).fetchall()
    return [dict(row) for row in rows]


def patient_for_intake_request(intake_id: str, practice_id: str) -> str:
    """A staff request may target an already shared, unconfirmed clinic identity."""
    with _connection() as connection:
        row = connection.execute("SELECT * FROM staff_intakes WHERE id=%s AND practice_id=%s FOR UPDATE", (intake_id, practice_id)).fetchone()
        if not row:
            raise LookupError("Insurance intake not found")
        for key in ("patient_id", "auto_patient_id"):
            candidate = connection.execute("SELECT * FROM staff_patients WHERE id=%s AND practice_id=%s", (row[key], practice_id)).fetchone() if row.get(key) else None
            if candidate and (key == "patient_id" or all(str(candidate[name]).strip().casefold() == str(row["fields"].get(name, "")).strip().casefold() for name in ("given_name", "family_name", "birth_date"))):
                return candidate["id"]
        fields = row["fields"]
        if not all(fields.get(key) for key in ("given_name", "family_name", "birth_date")):
            raise ValueError("Confirm the patient's name and date of birth before creating a patient-specific request.")
        patient_id = str(uuid4())
        connection.execute("""INSERT INTO staff_patients (id,practice_id,given_name,family_name,birth_date,email,identity_status,created_at)
            VALUES (%s,%s,%s,%s,%s,%s,'unverified',%s)""",
            (patient_id, practice_id, fields["given_name"], fields["family_name"], fields["birth_date"], fields.get("email"), now()))
        connection.execute("UPDATE staff_intakes SET auto_patient_id=%s WHERE id=%s AND practice_id=%s", (patient_id, intake_id, practice_id))
    return patient_id


def save_ecw_account_number(patient_id: str, practice_id: str, ecw_patient_id: str, account_number: str | None) -> None:
    """Refresh display metadata only on an existing verified eCW patient link."""
    if not account_number or not ecw_patient_id:
        return
    with _connection() as connection:
        connection.execute('UPDATE staff_patients SET ecw_account_number=%s WHERE id=%s AND practice_id=%s AND ecw_patient_id=%s',
                           (account_number, patient_id, practice_id, ecw_patient_id))


def save_ecw_visit_cache(patient_id: str, practice_id: str, ecw_patient_id: str, visits: list[dict]) -> None:
    """Keep only date-list fields from a complete, verified eCW read."""
    summary = [{"date": item.get("date"), "start": item.get("start"), "status": item.get("status")}
               for item in visits if item.get("from_ecw")]
    with _connection() as connection:
        connection.execute("""UPDATE staff_patients SET ecw_visit_cache=%s::jsonb,
            ecw_visit_cache_patient_id=%s, ecw_visit_cached_at=%s
            WHERE id=%s AND practice_id=%s AND ecw_patient_id=%s AND identity_status='confirmed'""",
            (json.dumps(summary), ecw_patient_id, now(), patient_id, practice_id, ecw_patient_id))


def linked_ecw_patient_ids(practice_id: str) -> dict[str, list[str]]:
    """Map verified eCW links to this practice's existing clinic patient IDs."""
    with _connection() as connection:
        rows = connection.execute("""SELECT id,ecw_patient_id FROM staff_patients
            WHERE practice_id=%s AND identity_status='confirmed' AND ecw_patient_id IS NOT NULL""",
            (practice_id,)).fetchall()
    linked: dict[str, list[str]] = {}
    for row in rows:
        linked.setdefault(row['ecw_patient_id'], []).append(row['id'])
    return linked


from app.core.staff_dashboard import patient_dashboard as _patient_dashboard


def patient_dashboard(practice_id: str) -> dict:
    """Build the clinic dashboard with this store's connection and identity hash."""
    return _patient_dashboard(practice_id, connection=_connection, hash_value=_hash)


def list_intakes(practice_id: str, query: str = "", status: str = "", offset: int = 0) -> list[dict]:
    with _connection() as connection:
        rows = connection.execute("""SELECT i.*, to_jsonb(p) AS patient FROM staff_intakes i
            LEFT JOIN staff_patients p ON p.id = i.patient_id AND p.practice_id = i.practice_id
            WHERE i.practice_id = %s AND COALESCE(i.source, '') <> 'ecw_lookup' AND (%s = '' OR i.status = %s)
              AND (%s = '' OR concat_ws(' ', p.given_name,p.family_name,p.birth_date,i.fields->>'member_name',i.fields->>'member_id',i.fields->>'payer') ILIKE %s)
            ORDER BY i.updated_at DESC,i.id DESC LIMIT 101 OFFSET %s""", (practice_id, status, status, query, "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%", offset)).fetchall()
    return [dict(row) for row in rows]


def find_patients(practice_id: str, query: str = "", given_name: str = "", family_name: str = "", birth_date: str = "") -> list[dict]:
    if len(query) < 2 and not (given_name and family_name and birth_date):
        return []
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    with _connection() as connection:
        rows = connection.execute("""SELECT * FROM staff_patients WHERE practice_id = %s
            AND ((%s <> '' AND concat_ws(' ',given_name,family_name,birth_date) ILIKE %s)
                OR (lower(given_name) = lower(%s) AND lower(family_name) = lower(%s) AND birth_date = %s))
            ORDER BY family_name,given_name LIMIT 30""", (practice_id, query, "%" + escaped + "%", given_name, family_name, birth_date)).fetchall()
    return [dict(row) for row in rows]


def save_extraction(intake_id: str, practice_id: str, fields: dict, evidence: dict, warning: str | None, manual_fields: dict | None = None) -> dict:
    manual_fields = manual_fields or {}
    merged_fields = {**manual_fields, **fields}
    field_sources = {key: "staff_entered" for key in manual_fields}
    field_sources.update({key: "card_ocr" for key in fields})
    with _connection() as connection:
        connection.execute("""UPDATE staff_intakes SET ocr_fields = %s::jsonb, ocr_evidence = %s::jsonb,
            fields = CASE WHEN patient_id IS NULL THEN %s::jsonb ELSE fields END,
            field_sources = CASE WHEN patient_id IS NULL THEN %s::jsonb ELSE field_sources END,
            warning = %s, updated_at = %s WHERE id = %s AND practice_id = %s""",
            (json.dumps(fields), json.dumps(evidence), json.dumps(merged_fields), json.dumps(field_sources), warning, now(), intake_id, practice_id))
    return get_intake(intake_id, practice_id)


def confirm_patient(intake_id: str, staff: dict, data: dict) -> dict | None:
    with _connection() as connection:
        intake = connection.execute("SELECT * FROM staff_intakes WHERE id = %s AND practice_id = %s FOR UPDATE", (intake_id, staff["practice_id"])).fetchone()
        if not intake:
            return None
        if intake["workflows"]:
            raise ValueError("Start a new intake before changing details used by an insurance workflow.")
        if intake["source"] not in {"clinicforce_qr", "ecw_lookup"} and not data.get("member_id"):
            raise ValueError("Confirm the insurance member ID before starting verification.")
        identity_changed = any(str(intake["fields"].get(key, "")).strip().casefold() != str(data[key]).strip().casefold() for key in ("given_name", "family_name", "birth_date"))
        ecw_patient_id = intake["fields"].get("ecw_patient_id") if intake["source"] == "ecw_lookup" else None
        if intake["source"] == "ecw_lookup" and not ecw_patient_id:
            raise ValueError("This intake was not verified in eCW. Start a new eCW lookup before continuing.")
        if ecw_patient_id and identity_changed:
            raise ValueError("The patient details changed after the eCW match. Start a new eCW lookup.")
        portal_patient_id = None if identity_changed else intake["source_portal_patient_id"]
        patient_id = data.get("patient_id")
        if intake.get("expected_patient_id"):
            expected = connection.execute("SELECT * FROM staff_patients WHERE id=%s AND practice_id=%s", (intake["expected_patient_id"], staff["practice_id"])).fetchone()
            if (not expected or (patient_id and patient_id != expected["id"])
                    or any(str(expected[key]).casefold() != str(data[key]).casefold() for key in ("given_name", "family_name", "birth_date"))):
                raise ValueError("These details differ from the patient this upload link was created for. Review the requested patient and uploaded card before confirming.")
            patient_id = expected["id"]
        if not patient_id and intake["patient_id"]:
            previous = connection.execute("SELECT * FROM staff_patients WHERE id = %s AND practice_id = %s", (intake["patient_id"], staff["practice_id"])).fetchone()
            if previous and all(str(previous[key]).casefold() == str(data[key]).casefold() for key in ("given_name", "family_name", "birth_date")):
                patient_id = previous["id"]
        automatic = None
        if intake.get("auto_patient_id"):
            automatic = connection.execute("SELECT * FROM staff_patients WHERE id=%s AND practice_id=%s FOR UPDATE", (intake["auto_patient_id"], staff["practice_id"])).fetchone()
        if not patient_id and automatic and automatic["identity_status"] == "unverified":
            patient_id = automatic["id"]
            connection.execute("""UPDATE staff_patients SET given_name=%s,family_name=%s,birth_date=%s,
                               ecw_account_number=CASE WHEN %s THEN NULL ELSE ecw_account_number END,
                               ecw_patient_id=CASE WHEN %s THEN NULL ELSE ecw_patient_id END
                               WHERE id=%s AND practice_id=%s""",
                               (data["given_name"], data["family_name"], data["birth_date"], identity_changed, identity_changed,
                                patient_id, staff["practice_id"]))
            if identity_changed:
                connection.execute("UPDATE staff_intakes SET source_portal_patient_id=NULL WHERE auto_patient_id=%s AND practice_id=%s", (patient_id, staff["practice_id"]))
        if patient_id:
            patient = connection.execute("SELECT * FROM staff_patients WHERE id = %s AND practice_id = %s", (patient_id, staff["practice_id"])).fetchone()
            if not patient or any(str(patient[key]).casefold() != str(data[key]).casefold() for key in ("given_name", "family_name", "birth_date")):
                raise ValueError("The selected patient does not match these details. Review the patient selection.")
        else:
            patient_id = str(uuid4())
            connection.execute("INSERT INTO staff_patients (id,practice_id,given_name,family_name,birth_date,created_at) VALUES (%s,%s,%s,%s,%s,%s)",
                               (patient_id, staff["practice_id"], data["given_name"], data["family_name"], data["birth_date"], now()))
        if ecw_patient_id:
            linked = connection.execute("SELECT id FROM staff_patients WHERE practice_id=%s AND ecw_patient_id=%s AND id<>%s",
                                        (staff["practice_id"], ecw_patient_id, patient_id)).fetchone()
            if linked:
                raise ValueError("This eCW patient is already linked to another clinic record. Select that record instead.")
            existing_link = connection.execute("SELECT ecw_patient_id FROM staff_patients WHERE id=%s AND practice_id=%s",
                                               (patient_id, staff["practice_id"])).fetchone()
            if existing_link and existing_link["ecw_patient_id"] not in {None, ecw_patient_id}:
                raise ValueError("The selected clinic record is linked to a different eCW patient.")
            connection.execute("UPDATE staff_patients SET ecw_patient_id=%s,ecw_account_number=COALESCE(%s,ecw_account_number) WHERE id=%s AND practice_id=%s",
                               (ecw_patient_id, intake['fields'].get('ecw_account_number'), patient_id, staff["practice_id"]))
        connection.execute("UPDATE staff_patients SET identity_status='confirmed',email=COALESCE(NULLIF(%s,''),email) WHERE id=%s AND practice_id=%s",
                           (data.get("email") or intake["fields"].get("email"), patient_id, staff["practice_id"]))
        if automatic and automatic["identity_status"] == "unverified" and automatic["id"] != patient_id:
            # A staff-selected existing record replaces this provisional identity only
            # within the same clinic, including any pending requests targeting it.
            connection.execute("UPDATE staff_intakes SET auto_patient_id=%s WHERE id=%s AND practice_id=%s", (patient_id, intake_id, staff["practice_id"]))
            links_exist = connection.execute("SELECT to_regclass('insurance_upload_links') AS name").fetchone()["name"]
            same_identity = all(str(automatic[key]).strip().casefold() == str(data[key]).strip().casefold() for key in ("given_name", "family_name", "birth_date"))
            if same_identity:
                connection.execute("UPDATE staff_intakes SET auto_patient_id=%s WHERE auto_patient_id=%s AND practice_id=%s", (patient_id, automatic["id"], staff["practice_id"]))
                connection.execute("UPDATE staff_intakes SET expected_patient_id=%s WHERE expected_patient_id=%s AND practice_id=%s", (patient_id, automatic["id"], staff["practice_id"]))
                if links_exist:
                    connection.execute("UPDATE insurance_upload_links SET expected_patient_id=%s WHERE expected_patient_id=%s AND practice_id=%s", (patient_id, automatic["id"], staff["practice_id"]))
            referenced = connection.execute("SELECT 1 FROM staff_intakes WHERE %s IN (patient_id,auto_patient_id,expected_patient_id) LIMIT 1", (automatic["id"],)).fetchone()
            if links_exist:
                referenced = referenced or connection.execute("SELECT 1 FROM insurance_upload_links WHERE expected_patient_id=%s LIMIT 1", (automatic["id"],)).fetchone()
            if not referenced:
                connection.execute("DELETE FROM staff_patients WHERE id=%s AND practice_id=%s", (automatic["id"], staff["practice_id"]))
        fields = {**intake["fields"], **{k: v for k, v in data.items() if k not in {"patient_id", "identity_confirmed"}}}
        sources = {**intake["field_sources"], **{key: "staff_confirmed" for key in data if key not in {"patient_id", "identity_confirmed"}}}
        connection.execute("""UPDATE staff_intakes SET patient_id = %s, source_portal_patient_id=%s, fields = %s::jsonb,
            field_sources = %s::jsonb, status = 'ready', events = events || %s::jsonb, updated_at = %s
            WHERE id = %s AND practice_id = %s""", (patient_id, portal_patient_id, json.dumps(fields), json.dumps(sources), json.dumps([_event("Patient details confirmed", staff)]), now(), intake_id, staff["practice_id"]))
    return get_intake(intake_id, staff["practice_id"])


def attach_workflow(intake_id: str, practice_id: str, version: str, case_id: str) -> dict | None:
    if version not in {"v1", "v2"}:
        raise ValueError("Unknown insurance workflow")
    with _connection() as connection:
        connection.execute("""UPDATE staff_intakes SET workflows = workflows || %s::jsonb,
            updated_at = %s WHERE id = %s AND practice_id = %s AND patient_id IS NOT NULL""",
            (json.dumps({version: case_id}), now(), intake_id, practice_id))
    return get_intake(intake_id, practice_id)


def add_event(intake_id: str, practice_id: str, action: str, actor: dict | str | None = None) -> None:
    with _connection() as connection:
        connection.execute("UPDATE staff_intakes SET events = events || %s::jsonb, updated_at = %s WHERE id = %s AND practice_id = %s",
                           (json.dumps([_event(action, actor)]), now(), intake_id, practice_id))


def list_library(practice_id: str) -> list[dict]:
    with _connection() as connection:
        rows = connection.execute("""SELECT id,practice_id,kind,label,payer,filename,content_type,object_key,
            created_at,effective_from,effective_to,created_by,sha256,extraction->'summary' AS extraction_summary
            FROM staff_library WHERE practice_id = %s ORDER BY created_at DESC, id DESC""", (practice_id,)).fetchall()
    return [dict(row) for row in rows]


def get_library(document_id: str, practice_id: str) -> dict | None:
    with _connection() as connection:
        row = connection.execute("SELECT * FROM staff_library WHERE id = %s AND practice_id = %s", (document_id, practice_id)).fetchone()
    return dict(row) if row else None


def create_library(staff: dict, document: dict) -> dict:
    with _connection() as connection:
        row = connection.execute("""INSERT INTO staff_library
            (id,practice_id,kind,label,payer,filename,content_type,object_key,created_at,effective_from,effective_to,created_by,sha256)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
            (document["id"], staff["practice_id"], document["kind"], document["label"], document["payer"], document["filename"],
             document["content_type"], document["object_key"], now(), document.get("effective_from"), document.get("effective_to"), staff["id"], document.get("sha256"))).fetchone()
    return dict(row)


def save_library_extraction(document_id: str, practice_id: str, extraction: dict) -> None:
    with _connection() as connection:
        connection.execute('UPDATE staff_library SET extraction=%s::jsonb, sha256=COALESCE(sha256,%s) WHERE id=%s AND practice_id=%s',
                           (json.dumps(extraction), extraction.get('sha256'), document_id, practice_id))
