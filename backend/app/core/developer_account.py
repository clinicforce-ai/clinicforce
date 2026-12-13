"""Provision the single issue reviewer from a one-way deployed credential."""

import os
from threading import Lock
from uuid import uuid4

from passlib.hash import pbkdf2_sha256
from app.core.shl import verify_password


USERNAME = "mustankap2@gmail.com"
PRACTICE = "__clinicforce_developer__"
_initialized = False
_lock = Lock()


def ensure_for(username: str) -> None:
    if username.strip().lower() == USERNAME:
        ensure_bootstrap()


def matches(username: str, password: str) -> bool:
    if username != USERNAME:
        return False
    password_hash = os.getenv("DEVELOPER_PASSWORD_HASH", "").strip()
    return bool(password_hash and verify_password(password, password_hash))


def ensure_bootstrap() -> None:
    global _initialized
    if _initialized:
        return
    with _lock:
        if _initialized:
            return
        password_hash = os.getenv("DEVELOPER_PASSWORD_HASH", "").strip()
        if not password_hash:
            _initialized = True
            return
        try:
            parsed = pbkdf2_sha256.from_string(password_hash)
            if not 29_000 <= parsed.rounds <= 2_000_000 or not parsed.checksum or len(parsed.salt) < 16:
                raise ValueError
        except ValueError:
            raise RuntimeError("Developer account setup is invalid") from None

        # Import here to keep staff_store's existing connection and schema ownership.
        from app.core import staff_store
        with staff_store._connection() as connection:
            row = connection.execute("SELECT id FROM staff_members WHERE username=%s FOR UPDATE",
                                     (USERNAME,)).fetchone()
            if not row:
                connection.execute("""INSERT INTO staff_members
                    (id,username,display_name,practice_id,practice_name,role,password_hash,created_at)
                    VALUES (%s,%s,%s,%s,%s,'developer',%s,%s) ON CONFLICT (username) DO NOTHING""",
                    (str(uuid4()), USERNAME, "ClinicForce developer", PRACTICE,
                     "ClinicForce", password_hash, staff_store.now()))
        _initialized = True
