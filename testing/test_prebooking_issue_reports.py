"""Synthetic report and reviewer checks; no email provider is used."""

import asyncio
import os
from io import BytesIO
from unittest.mock import Mock, patch
from uuid import uuid4

import fitz
import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.api.routers.staff_flow import staff_issues
from app.api.routers import staff as staff_api
from app.core import staff_store
from app.core import patient_store
from app.core import prebooking_issue_store
from app.core import prebooking_issue_storage as storage


ISSUE_ID = "de9c5441-af72-489f-9814-aef74d06f8e3"
FILE_ID = "24343092-1b52-4eba-96bc-d821492526bf"
STAFF = {"id": "staff-example", "practice_id": "practice-one", "role": "staff",
         "username": "reporter@example.com", "display_name": "Example Staff"}
DEVELOPER = {"id": "developer-example", "practice_id": "__clinicforce_developer__", "role": "developer"}
REPORT = {"id": ISSUE_ID, "practice_id": "practice-one", "created_by": STAFF["id"],
          "subject": "Estimate did not load", "description": "Synthetic screen error", "status": "draft"}
DETAIL = {"id": ISSUE_ID, "practice_id": "practice-one", "created_by": STAFF["id"], "subject": REPORT["subject"],
          "description": REPORT["description"], "created_at": "2026-01-01T00:00:00+00:00",
          "submitted_at": "2026-01-01T00:01:00+00:00", "reporter_name": "Example Staff",
          "reporter_login": "reporter@example.com"}
FILE = {"id": FILE_ID, "filename": "screenshot.pdf", "content_type": "application/pdf",
        "size_bytes": 12, "object_key": "clinicforce/prebooking-issues/example/file", "status": "ready"}


def app():
    instance = FastAPI()
    instance.include_router(staff_issues.router)
    return instance


def test_storage_and_long_documents_have_no_page_limit():
    assert storage.part_count(5_000_000_000_000) <= storage.MAX_PARTS
    pdf = fitz.open()
    for _ in range(120):
        pdf.new_page()
    data = pdf.tobytes()
    assert staff_issues.IssueFileCreate(filename="long.pdf", size_bytes=len(data))
    client = Mock()
    client.get_object.return_value = {"Body": BytesIO(data[:32])}
    with patch.object(storage, "_client", return_value=client), patch.object(storage, "_bucket", return_value="synthetic-bucket"):
        assert storage.signature_ok("synthetic-key", "application/pdf")
    pdf.close()


def test_staff_submission_saves_case_without_email(monkeypatch):
    monkeypatch.delenv("CLINIC_EMAIL_SENDER", raising=False)
    async def actor(_request):
        return STAFF
    async def run():
        with patch.object(staff_issues._staff, "require_staff", side_effect=actor), \
             patch.object(staff_issues.store, "create", return_value=REPORT), \
             patch.object(staff_issues.store, "get", return_value=REPORT), \
             patch.object(staff_issues.store, "submit", return_value={"id": ISSUE_ID, "status": "submitted"}) as submit:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://test") as client:
                created = await client.post("/api/staff/prebooking-issues", json={"subject": REPORT["subject"], "description": REPORT["description"]})
                submitted = await client.post(f"/api/staff/prebooking-issues/{ISSUE_ID}/submit")
                assert created.status_code == 201
                assert submitted.status_code == 200
                assert submitted.json()["status"] == "submitted"
                submit.assert_called_once_with(ISSUE_ID, STAFF["practice_id"])
    asyncio.run(run())


def test_other_staff_cannot_submit_case():
    async def other(_request):
        return {**STAFF, "id": "different-staff"}
    async def run():
        with patch.object(staff_issues._staff, "require_staff", side_effect=other), \
             patch.object(staff_issues.store, "get", return_value=REPORT), \
             patch.object(staff_issues.store, "submit") as submit:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://test") as client:
                assert (await client.post(f"/api/staff/prebooking-issues/{ISSUE_ID}/submit")).status_code == 404
                submit.assert_not_called()
    asyncio.run(run())


def test_developer_can_list_clinics_cases_and_files():
    async def reviewer(_request):
        return DEVELOPER
    async def run():
        with patch.object(staff_issues, "require_developer", side_effect=reviewer), \
             patch.object(staff_issues, "issue_actor", return_value=(DEVELOPER, DETAIL)), \
             patch.object(staff_issues.store, "clinics", return_value=[{"practice_id": "practice-one", "practice_name": "One", "issue_count": 1}]), \
             patch.object(staff_issues.store, "list_submitted", return_value=(1, [DETAIL])) as listed, \
             patch.object(staff_issues.store, "detail", return_value=DETAIL), \
             patch.object(staff_issues.store, "updates", return_value=[]), \
             patch.object(staff_issues.store, "files_page", return_value=(1, [FILE])):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://test") as client:
                assert (await client.get("/api/staff/prebooking-issues/clinics")).json()[0]["issue_count"] == 1
                assert (await client.get("/api/staff/prebooking-issues?practice_id=practice-one")).json()["issues"][0]["id"] == ISSUE_ID
                assert (await client.get(f"/api/staff/prebooking-issues/{ISSUE_ID}")).json()["files"][0]["id"] == FILE_ID
                listed.assert_called_once_with("practice-one", 1)
    asyncio.run(run())


def test_staff_cannot_read_developer_inbox():
    async def denied(_request):
        raise HTTPException(403, "Developer access is required")
    async def run():
        with patch.object(staff_issues, "require_developer", side_effect=denied), \
             patch.object(staff_issues.store, "list_submitted") as listed:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://test") as client:
                assert (await client.get("/api/staff/prebooking-issues?practice_id=practice-one")).status_code == 403
                listed.assert_not_called()
    asyncio.run(run())


def test_existing_sign_in_form_returns_issue_only_developer_session():
    async def run():
        with patch.object(staff_api.staff_store, "authenticate", return_value=(DEVELOPER, "synthetic-session")), \
             patch.object(staff_api.staff_store, "get_session", return_value=DEVELOPER), \
             patch.object(staff_api.staff_store, "list_intakes") as intakes:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://test",
                                         headers={"Origin": staff_api.PUBLIC_BASE_URL}) as client:
                signed = await client.post("/api/staff/login", json={"username": "reviewer@example.test", "password": "synthetic-password"})
                assert signed.status_code == 200
                assert signed.json()["staff"]["role"] == "developer"
                assert (await client.get("/api/staff/session")).json()["staff"]["role"] == "developer"
                assert (await client.get("/api/staff/intakes")).status_code == 403
                intakes.assert_not_called()
    asyncio.run(run())


def test_file_download_rechecks_clinic_or_developer_role():
    async def run():
        with patch.object(staff_api.staff_store, "get_session", return_value={**STAFF, "practice_id": "other-clinic"}) as session, \
             patch.object(staff_issues.store, "detail", return_value=DETAIL), \
             patch.object(staff_issues.store, "get_file", return_value=FILE), \
             patch.object(staff_issues.storage, "open_file", return_value=BytesIO(b"%PDF-synthetic")) as opened:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://test") as client:
                url = f"/api/staff/prebooking-issues/{ISSUE_ID}/files/{FILE_ID}/download"
                assert (await client.get(url)).status_code == 404
                opened.assert_not_called()
                session.return_value = DEVELOPER
                response = await client.get(url)
                assert response.status_code == 200
                assert response.content == b"%PDF-synthetic"
    asyncio.run(run())


def test_existing_clinic_account_can_use_separate_issue_only_credential(monkeypatch):
    reviewer_password = "synthetic-review-password"
    clinic_password = "synthetic-clinic-password"
    monkeypatch.setenv("DEVELOPER_PASSWORD_HASH", staff_store.hash_password(reviewer_password))
    row = {**STAFF, "username": staff_store.developer_account.USERNAME, "role": "admin",
           "password_hash": staff_store.hash_password(clinic_password)}

    class Connection:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def execute(self, query, _params=None):
            result = Mock()
            result.fetchone.return_value = {"attempts": 1} if "RETURNING attempts" in query else row
            return result

    with patch.object(staff_store, "ensure_bootstrap"), \
         patch.object(staff_store.developer_account, "ensure_bootstrap"), \
         patch.object(staff_store, "_connection", side_effect=Connection), \
         patch.object(staff_store, "create_session", return_value="synthetic-session") as issue_session:
        reviewer, _ = staff_store.authenticate(staff_store.developer_account.USERNAME, reviewer_password, "127.0.0.1")
        assert reviewer["role"] == "developer"
        assert issue_session.call_args.kwargs["scope"] == "developer"
        clinic, _ = staff_store.authenticate(staff_store.developer_account.USERNAME, clinic_password, "127.0.0.1")
        assert clinic["role"] == "admin"
        assert issue_session.call_args.kwargs["scope"] == "staff"


@pytest.mark.skipif(not os.getenv("STAFF_TEST_DATABASE_URL"), reason="Disposable PostgreSQL URL required")
def test_submitted_cases_are_persisted_and_scoped_by_clinic():
    first_id, second_id = str(uuid4()), str(uuid4())
    first_clinic, second_clinic = f"issue-clinic-{uuid4()}", f"issue-clinic-{uuid4()}"
    first_report = second_report = None
    with patch.object(patient_store, "DATABASE_URL", os.environ["STAFF_TEST_DATABASE_URL"]):
        with staff_store._connection() as connection:
            for actor_id, clinic_id, name in ((first_id, first_clinic, "First Clinic"),
                                               (second_id, second_clinic, "Second Clinic")):
                connection.execute("""INSERT INTO staff_members
                    (id,username,display_name,practice_id,practice_name,role,password_hash,created_at)
                    VALUES (%s,%s,%s,%s,%s,'staff',%s,%s)""",
                    (actor_id, f"{actor_id}@example.test", "Synthetic Staff", clinic_id,
                     name, staff_store.hash_password("synthetic-password"), staff_store.now()))
        try:
            first_report = prebooking_issue_store.create(first_clinic, first_id, "First issue", "Synthetic description")
            second_report = prebooking_issue_store.create(second_clinic, second_id, "Second issue", "Synthetic description")
            assert prebooking_issue_store.submit(first_report["id"], first_clinic)["status"] == "submitted"
            assert prebooking_issue_store.submit(second_report["id"], second_clinic)["status"] == "submitted"
            assert prebooking_issue_store.submit(first_report["id"], first_clinic)["status"] == "submitted"
            assert prebooking_issue_store.get(first_report["id"], second_clinic) is None
            assert prebooking_issue_store.list_submitted(first_clinic, 1)[1][0]["id"] == first_report["id"]
            assert prebooking_issue_store.list_submitted(second_clinic, 1)[1][0]["id"] == second_report["id"]
            assert prebooking_issue_store.list_mine(first_clinic, first_id, 1)[1][0]["id"] == first_report["id"]
            assert prebooking_issue_store.list_mine(first_clinic, second_id, 1)[0] == 0
            added = prebooking_issue_store.add_update(first_report["id"], first_clinic, first_id,
                                                       "Synthetic follow-up")
            assert added and prebooking_issue_store.updates(first_report["id"])[0]["body"] == "Synthetic follow-up"
            assert prebooking_issue_store.set_status(first_report["id"], "resolved", first_id)["status"] == "resolved"
            assert prebooking_issue_store.add_update(first_report["id"], first_clinic, first_id,
                                                     "Blocked while resolved") is None
            assert prebooking_issue_store.set_status(first_report["id"], "submitted", first_id)["status"] == "submitted"
            assert prebooking_issue_store.detail(first_report["id"])["reporter_login"] == f"{first_id}@example.test"
            counts = {item["practice_id"]: item["issue_count"] for item in prebooking_issue_store.clinics()}
            assert counts[first_clinic] == counts[second_clinic] == 1
        finally:
            with staff_store._connection() as connection:
                for report in (first_report, second_report):
                    if report:
                        connection.execute("DELETE FROM prebooking_issue_updates WHERE issue_id=%s", (report["id"],))
                        connection.execute("DELETE FROM prebooking_issue_reports WHERE id=%s", (report["id"],))
                connection.execute("DELETE FROM staff_members WHERE id IN (%s,%s)", (first_id, second_id))


@pytest.mark.skipif(not os.getenv("STAFF_TEST_DATABASE_URL"), reason="Disposable PostgreSQL URL required")
def test_bidirectional_issue_conversation_with_private_attachments():
    reporter_id, reviewer_id, other_id = (str(uuid4()) for _ in range(3))
    practice = f"issue-conversation-{uuid4()}"
    reporter = {**STAFF, "id": reporter_id, "practice_id": practice}
    reviewer = {**DEVELOPER, "id": reviewer_id, "display_name": "Synthetic Reviewer"}
    other = {**reporter, "id": other_id}
    issue_id = None

    async def run():
        nonlocal issue_id
        with patch.object(staff_store, "get_session", return_value=reporter) as session, \
             patch.object(storage, "start", return_value="synthetic-upload"), \
             patch.object(storage, "sign_part", return_value="https://example.test/upload"), \
             patch.object(storage, "complete") as completed, \
             patch.object(storage, "signature_ok", return_value=True), \
             patch.object(storage, "open_file", side_effect=lambda _key: BytesIO(b"%PDF-synthetic")), \
             patch.object(storage, "delete_all_versions") as removed:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://test",
                                         headers={"Origin": staff_api.PUBLIC_BASE_URL}) as client:
                created = await client.post("/api/staff/prebooking-issues",
                                            json={"subject": "Synthetic thread", "description": "Original issue"})
                assert created.status_code == 201
                issue_id = created.json()["id"]
                root = f"/api/staff/prebooking-issues/{issue_id}"
                async def upload(actor, filename, for_update=True):
                    session.return_value = actor
                    response = await client.post(f"{root}/files",
                                                 json={"filename": filename, "size_bytes": 14, "for_update": for_update})
                    assert response.status_code == 201, response.text
                    file_id = response.json()["id"]
                    assert (await client.post(f"{root}/files/{file_id}/parts/1")).status_code == 200
                    parts = {"parts": [{"part_number": 1, "etag": "a" * 32}]}
                    assert (await client.post(f"{root}/files/{file_id}/complete", json=parts)).status_code == 200
                    return file_id

                original_file = await upload(reporter, "original.pdf", for_update=False)
                assert (await client.post(f"{root}/submit")).status_code == 200
                assert (await client.post(f"{root}/updates", json={})).status_code == 422
                reviewer_file = await upload(reviewer, "reviewer.pdf")
                file_url = f"{root}/files/{reviewer_file}"
                for path in ("download", "preview"):
                    unpublished = await client.get(f"{file_url}/{path}")
                    assert unpublished.status_code == 404
                    assert unpublished.headers["cache-control"] == "no-store"
                original = (await client.get(root)).json()
                assert original["file_count"] == 1
                assert original["files"][0]["id"] == original_file
                session.return_value = reporter
                assert (await client.post(f"{root}/updates",
                                          json={"body": "Unexpected attachment", "file_ids": [reviewer_file]})).status_code == 422
                session.return_value = other
                assert (await client.post(f"{root}/updates", json={"body": "Unrelated"})).status_code == 404
                assert (await client.post(f"{root}/files", json={"filename": "other.pdf", "size_bytes": 14,
                                                                 "for_update": True})).status_code == 404
                session.return_value = reviewer
                comment = {"body": "Can you confirm?", "file_ids": [reviewer_file], "comment_id": str(uuid4())}
                reply = await client.post(f"{root}/updates", json=comment)
                assert reply.status_code == 201, reply.text
                assert reply.json()["author_role"] == "developer"
                assert (await client.post(f"{root}/updates", json=comment)).json()["id"] == reply.json()["id"]
                session.return_value = reporter
                detail = (await client.get(root)).json()
                assert detail["description"] == "Original issue"
                assert len(detail["updates"]) == 1
                assert detail["updates"][0]["files"][0]["filename"] == "reviewer.pdf"
                assert (await client.get(f"{file_url}/download")).content == b"%PDF-synthetic"
                assert (await client.get(f"{file_url}/preview")).status_code == 200
                reporter_file = await upload(reporter, "reporter.pdf")
                assert (await client.post(f"{root}/updates", json={"file_ids": [reporter_file]})).status_code == 201
                session.return_value = reviewer
                thread = (await client.get(root)).json()["updates"]
                assert [item["author_role"] for item in thread] == ["developer", "staff"]
                assert thread[1]["files"][0]["id"] == reporter_file
                assert (await client.get(f"{root}/files/{reporter_file}/download")).status_code == 200
                session.return_value = other
                assert (await client.get(f"{file_url}/download")).status_code == 404
                assert (await client.get(f"{file_url}/preview")).status_code == 404
                session.return_value = reviewer
                assert (await client.patch(f"{root}/status", json={"status": "resolved"})).status_code == 200
                assert (await client.post(f"{root}/updates", json={"body": "Closed"})).status_code == 409
                assert (await client.patch(f"{root}/status", json={"status": "submitted"})).status_code == 200
                assert (await client.delete(root)).status_code == 204
                assert removed.call_count == 3
                assert completed.call_count == 3

    with patch.object(patient_store, "DATABASE_URL", os.environ["STAFF_TEST_DATABASE_URL"]):
        with staff_store._connection() as connection:
            for actor in (reporter, reviewer, other):
                connection.execute("""INSERT INTO staff_members
                    (id,username,display_name,practice_id,practice_name,role,password_hash,created_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (actor["id"], f"{actor['id']}@example.test", actor["display_name"], actor["practice_id"],
                     "Synthetic Clinic", actor["role"], staff_store.hash_password("synthetic-password"), staff_store.now()))
        try:
            asyncio.run(run())
        finally:
            with staff_store._connection() as connection:
                if issue_id:
                    connection.execute("DELETE FROM prebooking_issue_files WHERE issue_id=%s", (issue_id,))
                    connection.execute("DELETE FROM prebooking_issue_updates WHERE issue_id=%s", (issue_id,))
                    connection.execute("DELETE FROM prebooking_issue_reports WHERE id=%s", (issue_id,))
                connection.execute("DELETE FROM staff_members WHERE id=ANY(%s)", ([reporter_id, reviewer_id, other_id],))
