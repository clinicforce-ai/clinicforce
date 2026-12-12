"""Synthetic issue reporting checks. SES and S3 are always mocked here."""

import asyncio
from email import message_from_bytes
from email.policy import SMTP
from io import BytesIO
from unittest.mock import Mock, patch

import httpx
import fitz
from fastapi import FastAPI

from app.api.routers.staff_flow import staff_issues
from app.core import prebooking_issue_email as mail
from app.core import prebooking_issue_storage as storage


ISSUE_ID = "de9c5441-af72-489f-9814-aef74d06f8e3"
FILE_ID = "24343092-1b52-4eba-96bc-d821492526bf"
ACTOR = {"id": "staff-example", "practice_id": "practice-one",
         "username": "reporter@example.com", "display_name": "Example Staff"}
REPORT = {"id": ISSUE_ID, "practice_id": "practice-one", "created_by": ACTOR["id"],
          "subject": "Estimate did not load", "description": "The screen showed a synthetic error.",
          "reporter_name": "Example Staff", "reporter_email": "reporter@example.com",
          "status": "draft"}
PDF = {"id": FILE_ID, "filename": "screenshot.pdf", "content_type": "application/pdf",
       "size_bytes": 12, "object_key": "clinicforce/prebooking-issues/example/file",
       "status": "ready"}


def test_small_original_is_attached_and_all_files_have_staff_links(monkeypatch):
    monkeypatch.setenv("CLINIC_EMAIL_SENDER", "noreply@example.com")
    monkeypatch.setenv("PREBOOKING_ISSUE_EMAIL_RECIPIENT", "mustankap2@gmail.com")
    monkeypatch.setenv("S3_BUCKET", "synthetic-bucket")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://app.example.test")
    small = {**PDF, "size_bytes": 12}
    large = {**PDF, "id": "other-file", "filename": "long.pdf", "size_bytes": 20 * 1024 * 1024,
             "object_key": "clinicforce/prebooking-issues/example/large"}
    ses = Mock()
    ses.send_email.return_value = {"MessageId": "ses-synthetic-message"}
    with patch.object(mail.storage, "open_file", return_value=BytesIO(b"%PDF-example")) as opened:
        with patch.object(mail.boto3, "client", return_value=ses):
            assert mail.send(REPORT, [small, large]) == "ses-synthetic-message"
    opened.assert_called_once_with(small["object_key"])
    raw = ses.send_email.call_args.kwargs["Content"]["Raw"]["Data"]
    message = message_from_bytes(raw, policy=SMTP)
    assert message["To"] == "mustankap2@gmail.com"
    assert message["From"].addresses[0].addr_spec == "noreply@example.com"
    assert message["From"].addresses[0].display_name == "Example Staff via ClinicForce"
    assert message["Reply-To"].addresses[0].addr_spec == "reporter@example.com"
    assert message["Subject"] == "Pre-booking issue: Estimate did not load"
    assert [part.get_filename() for part in message.walk() if part.get_filename()] == ["screenshot.pdf"]
    body = message.get_body(preferencelist=("plain",)).get_content()
    assert REPORT["description"] in body
    assert "Reported by: Example Staff <reporter@example.com>" in body
    assert f"/{FILE_ID}/download" in body
    assert "/other-file/download" in body
    assert "download after signing in" in body
    ses.send_email.assert_called_once()


def test_large_report_uses_links_without_reading_file_or_sending_test_email(monkeypatch):
    monkeypatch.setenv("CLINIC_EMAIL_SENDER", "noreply@example.com")
    monkeypatch.setenv("PREBOOKING_ISSUE_EMAIL_RECIPIENT", "mustankap2@gmail.com")
    monkeypatch.setenv("S3_BUCKET", "synthetic-bucket")
    large = {**PDF, "size_bytes": mail.MAX_ATTACHED_BYTES + 1}
    ses = Mock()
    ses.send_email.return_value = {"MessageId": "ses-synthetic-message"}
    with patch.object(mail.storage, "open_file", side_effect=AssertionError("large file read")):
        with patch.object(mail.boto3, "client", return_value=ses):
            mail.send(REPORT, [large])
    message = message_from_bytes(ses.send_email.call_args.kwargs["Content"]["Raw"]["Data"], policy=SMTP)
    assert not [part for part in message.walk() if part.get_filename()]
    assert "download after signing in" in message.get_body(preferencelist=("plain",)).get_content()


def test_storage_part_size_avoids_fixed_file_or_page_count():
    assert storage.part_count(1) == 1
    assert storage.part_count(20 * 1024 * 1024) == 3
    assert storage.part_count(5_000_000_000_000) <= storage.MAX_PARTS
    assert storage.part_size(5_000_000_000_000) <= storage.PART_MAX


def test_long_pdf_and_supported_image_office_signatures_without_page_limits():
    pdf = fitz.open()
    for _ in range(120):
        pdf.new_page()
    cases = [
        ("long.pdf", "application/pdf", pdf.tobytes()),
        ("image.png", "image/png", b"\x89PNG\r\n\x1a\nsynthetic"),
        ("workbook.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
         b"PK\x03\x04synthetic"),
        ("notes.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         b"PK\x03\x04synthetic"),
    ]
    for filename, content_type, data in cases:
        assert staff_issues.IssueFileCreate(filename=filename, size_bytes=len(data))
        client = Mock()
        client.get_object.return_value = {"Body": BytesIO(data[:32])}
        with patch.object(storage, "_client", return_value=client):
            with patch.object(storage, "_bucket", return_value="synthetic-bucket"):
                assert storage.signature_ok("synthetic-key", content_type)
    pdf.close()


def test_issue_email_is_disabled_without_a_recipient(monkeypatch):
    monkeypatch.setenv("CLINIC_EMAIL_SENDER", "noreply@example.com")
    monkeypatch.setenv("S3_BUCKET", "synthetic-bucket")
    monkeypatch.delenv("PREBOOKING_ISSUE_EMAIL_RECIPIENT", raising=False)
    assert not mail.configured()
    with patch.object(mail.boto3, "client", side_effect=AssertionError("SES must not be called")):
        try:
            mail.send(REPORT, [])
        except RuntimeError as error:
            assert "not configured" in str(error)
        else:
            raise AssertionError("An unconfigured recipient must block sends.")


def test_report_routes_keep_practice_scope_and_do_not_resend():
    app = FastAPI()
    app.include_router(staff_issues.router)

    async def actor(_request):
        return ACTOR

    async def run():
        with patch.object(staff_issues._staff, "require_staff", side_effect=actor):
            with patch.object(staff_issues.store, "get", return_value=None) as get_report:
                with patch.object(staff_issues.mail, "send", side_effect=AssertionError("email sent")):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                  base_url="http://test") as client:
                        response = await client.post(f"/api/staff/prebooking-issues/{ISSUE_ID}/submit")
                        assert response.status_code == 404
                        get_report.assert_called_once_with(ISSUE_ID, ACTOR["practice_id"])
            with patch.object(staff_issues.store, "get", return_value={**REPORT, "status": "sent"}):
                with patch.object(staff_issues.mail, "send", side_effect=AssertionError("duplicate email")):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                  base_url="http://test") as client:
                        response = await client.post(f"/api/staff/prebooking-issues/{ISSUE_ID}/submit")
                        assert response.status_code == 200
                        assert response.json()["status"] == "sent"

    asyncio.run(run())


def test_only_the_authenticated_report_creator_can_submit():
    app = FastAPI()
    app.include_router(staff_issues.router)

    async def other_staff(_request):
        return {**ACTOR, "id": "staff-other"}

    async def run():
        with patch.object(staff_issues._staff, "require_staff", side_effect=other_staff):
            with patch.object(staff_issues.store, "get", return_value=REPORT):
                with patch.object(staff_issues.store, "claim_send",
                                  side_effect=AssertionError("another staff member claimed the report")):
                    with patch.object(staff_issues.mail, "send",
                                      side_effect=AssertionError("another staff member sent the email")):
                        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                      base_url="http://test") as client:
                            response = await client.post(f"/api/staff/prebooking-issues/{ISSUE_ID}/submit")
                            assert response.status_code == 404

    asyncio.run(run())


def test_legacy_staff_account_without_email_cannot_start_a_report():
    app = FastAPI()
    app.include_router(staff_issues.router)

    async def legacy_staff(_request):
        return {**ACTOR, "username": "legacy-login"}

    async def run():
        with patch.object(staff_issues._staff, "require_staff", side_effect=legacy_staff):
            with patch.object(staff_issues.store, "create",
                              side_effect=AssertionError("report started without a staff email")):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                              base_url="http://test") as client:
                    response = await client.post("/api/staff/prebooking-issues",
                        json={"subject": "Synthetic subject", "description": "Synthetic description"})
                    assert response.status_code == 422
                    assert "staff account email" in response.json()["detail"]

    asyncio.run(run())


def test_submit_email_uncertainty_is_saved_and_never_retried():
    app = FastAPI()
    app.include_router(staff_issues.router)

    async def actor(_request):
        return ACTOR

    async def run():
        with patch.object(staff_issues._staff, "require_staff", side_effect=actor):
            with patch.object(staff_issues.store, "get", return_value=REPORT):
                with patch.object(staff_issues.store, "claim_send", return_value=(REPORT, [PDF])):
                    with patch.object(staff_issues.mail, "send", side_effect=TimeoutError("synthetic timeout")) as send:
                        with patch.object(staff_issues.store, "finish_send") as finish:
                            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                          base_url="http://test") as client:
                                response = await client.post(f"/api/staff/prebooking-issues/{ISSUE_ID}/submit")
                                assert response.status_code == 202
                                assert response.json()["status"] == "email_unconfirmed"
                            send.assert_called_once()
                            finish.assert_called_once_with(ISSUE_ID, None)

    asyncio.run(run())


def test_report_file_view_escapes_names_and_rechecks_practice():
    app = FastAPI()
    app.include_router(staff_issues.router)

    async def actor(_request):
        return ACTOR

    async def run():
        with patch.object(staff_issues._staff, "require_staff", side_effect=actor):
            with patch.object(staff_issues.store, "get", return_value=None):
                with patch.object(staff_issues.store, "files_page",
                                  side_effect=AssertionError("cross-practice read")):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                  base_url="http://test") as client:
                        denied = await client.get(f"/api/staff/prebooking-issues/{ISSUE_ID}/view")
                        assert denied.status_code == 404
            with patch.object(staff_issues.store, "get", return_value=REPORT):
                with patch.object(staff_issues.store, "files_page", return_value=(
                        1, [{**PDF, "filename": '<script>alert("x")</script>.pdf'}])):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                  base_url="http://test") as client:
                        shown = await client.get(f"/api/staff/prebooking-issues/{ISSUE_ID}/view")
                        assert shown.status_code == 200
                        assert "<script>" not in shown.text
                        assert "&lt;script&gt;" in shown.text
                        assert FILE_ID in shown.text
                        assert shown.headers["cache-control"] == "no-store"

    asyncio.run(run())
