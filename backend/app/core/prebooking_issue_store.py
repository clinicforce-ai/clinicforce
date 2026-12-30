"""Practice-scoped staff issue reports and optional visit context."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from threading import Lock
from uuid import uuid4

from app.core import object_store, prebooking_issue_storage as storage, staff_store


_initialized = False
_lock = Lock()


def _connection():
    global _initialized
    connection = staff_store._connection()
    try:
        if not _initialized:
            with _lock:
                if not _initialized:
                    connection.execute("SELECT pg_advisory_xact_lock(%s)", (8_240_715_341,))
                    connection.execute("""CREATE TABLE IF NOT EXISTS prebooking_issue_reports (
                        id TEXT PRIMARY KEY, practice_id TEXT NOT NULL,
                        created_by TEXT NOT NULL REFERENCES staff_members(id),
                        subject TEXT NOT NULL, description TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (status IN ('draft','submitted')),
                        created_at TEXT NOT NULL, submitted_at TEXT,
                        resolved_at TEXT, resolved_by TEXT
                    )""")
                    connection.execute("ALTER TABLE prebooking_issue_reports ADD COLUMN IF NOT EXISTS resolved_at TEXT")
                    connection.execute("ALTER TABLE prebooking_issue_reports ADD COLUMN IF NOT EXISTS resolved_by TEXT")
                    connection.execute("ALTER TABLE prebooking_issue_reports ADD COLUMN IF NOT EXISTS patient_name TEXT")
                    connection.execute("ALTER TABLE prebooking_issue_reports ADD COLUMN IF NOT EXISTS account_number TEXT")
                    connection.execute("ALTER TABLE prebooking_issue_reports ADD COLUMN IF NOT EXISTS visit_at TEXT")
                    connection.execute("ALTER TABLE prebooking_issue_reports DROP CONSTRAINT IF EXISTS prebooking_issue_reports_status_check")
                    connection.execute("""UPDATE prebooking_issue_reports SET status='submitted'
                        WHERE status IN ('sending','sent','email_unconfirmed')""")
                    connection.execute("ALTER TABLE prebooking_issue_reports ADD CONSTRAINT prebooking_issue_reports_status_check CHECK (status IN ('draft','submitted','resolved','deleting'))")
                    connection.execute("ALTER TABLE prebooking_issue_reports DROP COLUMN IF EXISTS email_message_id")
                    connection.execute("""CREATE INDEX IF NOT EXISTS prebooking_issue_reports_practice
                        ON prebooking_issue_reports (practice_id,created_at DESC)""")
                    connection.execute("""CREATE TABLE IF NOT EXISTS prebooking_issue_files (
                        id TEXT PRIMARY KEY, issue_id TEXT NOT NULL REFERENCES prebooking_issue_reports(id),
                        filename TEXT NOT NULL, content_type TEXT NOT NULL,
                        size_bytes BIGINT NOT NULL, object_key TEXT NOT NULL UNIQUE,
                        upload_id TEXT, status TEXT NOT NULL
                            CHECK (status IN ('starting','uploading','ready','failed')),
                        created_at TEXT NOT NULL, completed_at TEXT
                    )""")
                    connection.execute("""CREATE INDEX IF NOT EXISTS prebooking_issue_files_issue
                        ON prebooking_issue_files (issue_id,created_at)""")
                    connection.execute("""CREATE TABLE IF NOT EXISTS prebooking_issue_updates (
                        id TEXT PRIMARY KEY, issue_id TEXT NOT NULL REFERENCES prebooking_issue_reports(id),
                        author_id TEXT NOT NULL REFERENCES staff_members(id),
                        body TEXT NOT NULL, created_at TEXT NOT NULL
                    )""")
                    connection.execute("""CREATE INDEX IF NOT EXISTS prebooking_issue_updates_issue
                        ON prebooking_issue_updates (issue_id,created_at,id)""")
                    connection.execute("ALTER TABLE prebooking_issue_updates ADD COLUMN IF NOT EXISTS author_role TEXT NOT NULL DEFAULT 'staff'")
                    connection.execute("ALTER TABLE prebooking_issue_files ADD COLUMN IF NOT EXISTS comment_author_id TEXT")
                    connection.execute("""ALTER TABLE prebooking_issue_files ADD COLUMN IF NOT EXISTS
                        update_id TEXT REFERENCES prebooking_issue_updates(id)""")
                    connection.commit()
                    _initialized = True
    except Exception:
        connection.close()
        raise
    return connection


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def create(practice_id: str, actor_id: str, subject: str, description: str,
           patient_name: str | None = None, account_number: str | None = None,
           visit_at: str | None = None) -> dict:
    report = {"id": str(uuid4()), "practice_id": practice_id, "created_by": actor_id,
              "subject": subject, "description": description, "status": "draft",
              "created_at": _now()}
    with _connection() as connection:
        connection.execute("""INSERT INTO prebooking_issue_reports
            (id,practice_id,created_by,subject,description,status,created_at,
             patient_name,account_number,visit_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (report["id"], practice_id, actor_id, subject, description, "draft", report["created_at"],
             patient_name, account_number, visit_at))
    return report


def get(issue_id: str, practice_id: str) -> dict | None:
    with _connection() as connection:
        row = connection.execute("""SELECT id,practice_id,created_by,subject,description,status,
            created_at,submitted_at FROM prebooking_issue_reports
            WHERE id=%s AND practice_id=%s""", (issue_id, practice_id)).fetchone()
        return dict(row) if row else None


def files_page(issue_id: str, page: int, limit: int = 100) -> tuple[int, list[dict]]:
    with _connection() as connection:
        total = connection.execute("""SELECT COUNT(*) AS total FROM prebooking_issue_files
            WHERE issue_id=%s AND status='ready' AND comment_author_id IS NULL""", (issue_id,)).fetchone()["total"]
        rows = connection.execute("""SELECT id,filename,content_type,size_bytes FROM prebooking_issue_files
            WHERE issue_id=%s AND status='ready' AND comment_author_id IS NULL ORDER BY created_at,id LIMIT %s OFFSET %s""",
            (issue_id, limit, (page - 1) * limit)).fetchall()
        return total, [dict(row) for row in rows]


def get_file(issue_id: str, file_id: str) -> dict | None:
    with _connection() as connection:
        row = connection.execute("""SELECT id,issue_id,filename,content_type,size_bytes,
            object_key,upload_id,status,created_at,completed_at,comment_author_id,update_id FROM prebooking_issue_files
            WHERE issue_id=%s AND id=%s""", (issue_id, file_id)).fetchone()
        return dict(row) if row else None


def add_file(issue_id: str, practice_id: str, filename: str, content_type: str, size: int,
             comment_author_id: str | None = None) -> dict | None:
    file_id = str(uuid4())
    key = "/".join((object_store.S3_PREFIX, "prebooking-issues",
                    hashlib.sha256(practice_id.encode()).hexdigest(), issue_id, file_id))
    created_at = _now()
    with _connection() as connection:
        report = connection.execute("""SELECT status FROM prebooking_issue_reports
            WHERE id=%s AND practice_id=%s FOR UPDATE""", (issue_id, practice_id)).fetchone()
        expected_status = "submitted" if comment_author_id else "draft"
        if not report or report["status"] != expected_status:
            return None
        connection.execute("""INSERT INTO prebooking_issue_files
            (id,issue_id,filename,content_type,size_bytes,object_key,status,created_at,comment_author_id)
            VALUES (%s,%s,%s,%s,%s,%s,'starting',%s,%s)""",
            (file_id, issue_id, filename, content_type, size, key, created_at, comment_author_id))
    return {"id": file_id, "issue_id": issue_id, "filename": filename,
            "content_type": content_type, "size_bytes": size, "object_key": key,
            "status": "starting", "created_at": created_at}


def set_upload(file_id: str, upload_id: str) -> None:
    with _connection() as connection:
        connection.execute("""UPDATE prebooking_issue_files SET upload_id=%s,status='uploading'
            WHERE id=%s AND status='starting'""", (upload_id, file_id))


def set_file_status(file_id: str, status: str) -> None:
    with _connection() as connection:
        connection.execute("""UPDATE prebooking_issue_files SET status=%s,completed_at=%s
            WHERE id=%s AND status IN ('starting','uploading')""",
            (status, _now() if status == "ready" else None, file_id))


def complete_file(issue_id: str, item: dict, parts: list[dict]) -> str | None:
    """Serialize final S3 writes with issue resolution and permanent deletion."""
    with _connection() as connection:
        report = connection.execute("SELECT status FROM prebooking_issue_reports WHERE id=%s FOR UPDATE",
                                    (issue_id,)).fetchone()
        expected_status = "submitted" if item.get("comment_author_id") else "draft"
        if not report or report["status"] != expected_status:
            return "This file cannot be completed."
        current = connection.execute("SELECT status,update_id FROM prebooking_issue_files WHERE id=%s",
                                     (item["id"],)).fetchone()
        if not current or current["update_id"] or current["status"] not in ("uploading", "ready"):
            return "This file cannot be completed."
        if current["status"] == "ready":
            return None
        error = None
        try:
            storage.complete(item["object_key"], item["upload_id"], parts, item["size_bytes"])
            if not storage.signature_ok(item["object_key"], item["content_type"]):
                storage.delete(item["object_key"])
                error = "The file content does not match its type. Add the correct file."
        except ValueError as caught:
            error = str(caught)
        connection.execute("UPDATE prebooking_issue_files SET status=%s,completed_at=%s WHERE id=%s",
                           ("failed" if error else "ready", None if error else _now(), item["id"]))
        return error


def submit(issue_id: str, practice_id: str) -> dict | None:
    with _connection() as connection:
        report = connection.execute("""SELECT id,status FROM prebooking_issue_reports
            WHERE id=%s AND practice_id=%s FOR UPDATE""",
            (issue_id, practice_id)).fetchone()
        if not report:
            return None
        if report["status"] == "submitted":
            return {"id": issue_id, "status": "submitted"}
        if report["status"] != "draft":
            return None
        incomplete = connection.execute("""SELECT 1 FROM prebooking_issue_files
            WHERE issue_id=%s AND status!='ready' LIMIT 1""", (issue_id,)).fetchone()
        if incomplete:
            raise ValueError("Wait for every file to finish uploading before submitting.")
        connection.execute("""UPDATE prebooking_issue_reports SET status='submitted',submitted_at=%s
            WHERE id=%s""", (_now(), issue_id))
        return {"id": issue_id, "status": "submitted"}


def clinics() -> list[dict]:
    with _connection() as connection:
        rows = connection.execute("""SELECT m.practice_id, MAX(m.practice_name) AS practice_name,
            COUNT(DISTINCT r.id) AS issue_count FROM staff_members m
            LEFT JOIN prebooking_issue_reports r ON r.practice_id=m.practice_id
                AND r.status IN ('submitted','resolved','deleting')
            WHERE m.role IN ('staff','admin')
            GROUP BY m.practice_id ORDER BY practice_name, m.practice_id""").fetchall()
        return [dict(row) for row in rows]


def list_submitted(practice_id: str, page: int, limit: int = 50) -> tuple[int, list[dict]]:
    with _connection() as connection:
        total = connection.execute("""SELECT COUNT(*) AS total FROM prebooking_issue_reports
            WHERE practice_id=%s AND status IN ('submitted','resolved','deleting')""", (practice_id,)).fetchone()["total"]
        rows = connection.execute("""SELECT r.id,r.subject,r.description,r.status,r.resolved_at,r.created_at,r.submitted_at,
            r.patient_name,r.account_number,r.visit_at,
            m.display_name AS reporter_name,m.username AS reporter_login
            FROM prebooking_issue_reports r JOIN staff_members m ON m.id=r.created_by
            WHERE r.practice_id=%s AND r.status IN ('submitted','resolved','deleting')
            ORDER BY r.submitted_at DESC,r.id DESC LIMIT %s OFFSET %s""",
            (practice_id, limit, (page - 1) * limit)).fetchall()
        return total, [dict(row) for row in rows]


def list_mine(practice_id: str, actor_id: str, page: int, limit: int = 50) -> tuple[int, list[dict]]:
    with _connection() as connection:
        total = connection.execute("""SELECT COUNT(*) AS total FROM prebooking_issue_reports
            WHERE practice_id=%s AND created_by=%s AND status IN ('submitted','resolved','deleting')""",
            (practice_id, actor_id)).fetchone()["total"]
        rows = connection.execute("""SELECT r.id,r.subject,r.description,r.status,r.resolved_at,r.created_at,r.submitted_at,
            r.patient_name,r.account_number,r.visit_at,
            m.display_name AS reporter_name,m.username AS reporter_login
            FROM prebooking_issue_reports r JOIN staff_members m ON m.id=r.created_by
            WHERE r.practice_id=%s AND r.created_by=%s AND r.status IN ('submitted','resolved','deleting')
            ORDER BY r.submitted_at DESC,r.id DESC LIMIT %s OFFSET %s""",
            (practice_id, actor_id, limit, (page - 1) * limit)).fetchall()
        return total, [dict(row) for row in rows]


def detail(issue_id: str) -> dict | None:
    with _connection() as connection:
        row = connection.execute("""SELECT r.id,r.practice_id,r.created_by,r.subject,r.description,r.status,r.resolved_at,r.created_at,
            r.patient_name,r.account_number,r.visit_at,
            r.submitted_at,m.display_name AS reporter_name,m.username AS reporter_login
            FROM prebooking_issue_reports r JOIN staff_members m ON m.id=r.created_by
            WHERE r.id=%s AND r.status IN ('submitted','resolved','deleting')""", (issue_id,)).fetchone()
        return dict(row) if row else None


def updates(issue_id: str) -> list[dict]:
    with _connection() as connection:
        rows = connection.execute("""SELECT u.id,u.body,u.created_at,u.author_role,m.display_name AS author_name
            FROM prebooking_issue_updates u JOIN staff_members m ON m.id=u.author_id
            WHERE u.issue_id=%s ORDER BY u.created_at,u.id""", (issue_id,)).fetchall()
        files = connection.execute("""SELECT id,update_id,filename,content_type,size_bytes
            FROM prebooking_issue_files WHERE issue_id=%s AND update_id IS NOT NULL AND status='ready'
            ORDER BY created_at,id""", (issue_id,)).fetchall()
        by_update = {row["id"]: {**row, "files": []} for row in rows}
        for file in files:
            if file["update_id"] in by_update:
                by_update[file["update_id"]]["files"].append({key: value for key, value in file.items() if key != "update_id"})
        return list(by_update.values())


def add_update(issue_id: str, practice_id: str, actor_id: str, body: str,
               *, developer: bool = False, file_ids: list[str] | None = None,
               comment_id: str | None = None) -> dict | None:
    file_ids = file_ids or []
    with _connection() as connection:
        report = connection.execute("""SELECT status FROM prebooking_issue_reports
            WHERE id=%s AND (%s OR (practice_id=%s AND created_by=%s)) FOR UPDATE""",
            (issue_id, developer, practice_id, actor_id)).fetchone()
        if not report:
            return None
        role = "developer" if developer else "staff"
        if comment_id:
            existing = connection.execute("""SELECT id,issue_id,author_id,body,created_at,author_role
                FROM prebooking_issue_updates WHERE id=%s""", (comment_id,)).fetchone()
            if existing:
                if (existing["issue_id"], existing["author_id"], existing["author_role"], existing["body"]) != (
                        issue_id, actor_id, role, body):
                    raise ValueError("This comment reference has already been used.")
                files = connection.execute("""SELECT id,filename,content_type,size_bytes
                    FROM prebooking_issue_files WHERE update_id=%s ORDER BY created_at,id""",
                    (comment_id,)).fetchall()
                if {file["id"] for file in files} != set(file_ids):
                    raise ValueError("This comment reference has already been used.")
                return {"id": comment_id, "body": body, "created_at": existing["created_at"],
                        "author_role": role, "files": [dict(file) for file in files]}
        if report["status"] != "submitted":
            return None
        files = []
        if file_ids:
            files = connection.execute("""SELECT id,filename,content_type,size_bytes FROM prebooking_issue_files
                WHERE issue_id=%s AND comment_author_id=%s AND status='ready'
                    AND update_id IS NULL AND id=ANY(%s)
                ORDER BY created_at,id""", (issue_id, actor_id, file_ids)).fetchall()
            if len(files) != len(file_ids):
                raise ValueError("Every attachment must be uploaded by you for this issue before posting.")
        update = {"id": comment_id or str(uuid4()), "body": body, "created_at": _now(),
                  "author_role": role, "files": [dict(file) for file in files]}
        inserted = connection.execute("""INSERT INTO prebooking_issue_updates
            (id,issue_id,author_id,body,created_at,author_role)
            VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING RETURNING id""",
            (update["id"], issue_id, actor_id, body, update["created_at"], update["author_role"])).fetchone()
        if not inserted:
            raise ValueError("This comment reference has already been used.")
        if files:
            connection.execute("UPDATE prebooking_issue_files SET update_id=%s WHERE id=ANY(%s)",
                               (update["id"], file_ids))
        return update


def set_status(issue_id: str, target: str, actor_id: str) -> dict | None:
    """Resolve or reopen a submitted case; deleting cases cannot be changed."""
    with _connection() as connection:
        row = connection.execute("""UPDATE prebooking_issue_reports SET status=%s,
            resolved_at=%s,resolved_by=%s WHERE id=%s AND status IN ('submitted','resolved')
            RETURNING id,status,resolved_at""",
            (target, _now() if target == "resolved" else None,
             actor_id if target == "resolved" else None, issue_id)).fetchone()
        return dict(row) if row else None


def begin_delete(issue_id: str) -> list[dict] | None:
    """Keep the case visible for retry until every S3 version is removed."""
    with _connection() as connection:
        report = connection.execute("""SELECT status FROM prebooking_issue_reports
            WHERE id=%s FOR UPDATE""", (issue_id,)).fetchone()
        if not report or report["status"] not in ("submitted", "resolved", "deleting"):
            return None
        connection.execute("UPDATE prebooking_issue_reports SET status='deleting' WHERE id=%s", (issue_id,))
        rows = connection.execute("""SELECT object_key FROM prebooking_issue_files
            WHERE issue_id=%s""", (issue_id,)).fetchall()
        return [dict(row) for row in rows]


def finish_delete(issue_id: str) -> None:
    with _connection() as connection:
        report = connection.execute("""SELECT status FROM prebooking_issue_reports
            WHERE id=%s FOR UPDATE""", (issue_id,)).fetchone()
        if not report or report["status"] != "deleting":
            return
        connection.execute("DELETE FROM prebooking_issue_files WHERE issue_id=%s", (issue_id,))
        connection.execute("DELETE FROM prebooking_issue_updates WHERE issue_id=%s", (issue_id,))
        connection.execute("DELETE FROM prebooking_issue_reports WHERE id=%s", (issue_id,))
