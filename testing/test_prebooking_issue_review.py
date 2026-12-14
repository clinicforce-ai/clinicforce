"""Synthetic case review checks. No email or production data is used."""

import asyncio
import shutil
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from fastapi import HTTPException
import pytest

from app.api.routers.staff_flow import staff_issues
from app.core import prebooking_issue_preview as preview
from app.core import prebooking_issue_storage as storage


ISSUE = "de9c5441-af72-489f-9814-aef74d06f8e3"
FILE = "24343092-1b52-4eba-96bc-d821492526bf"
KEY = "clinicforce/prebooking-issues/synthetic/file"
ACTOR = {"id": "synthetic-reviewer", "role": "developer"}
REPORT = {"id": ISSUE, "practice_id": "synthetic-clinic", "status": "submitted"}
ITEM = {"id": FILE, "filename": "example.pdf", "content_type": "application/pdf",
        "object_key": KEY, "status": "ready"}


def test_versioned_s3_delete_removes_exact_key_versions_and_markers():
    client = Mock()
    client.get_paginator.return_value.paginate.return_value = [
        {"Versions": [{"Key": KEY, "VersionId": "old"},
                      {"Key": KEY + "-other", "VersionId": "untouched"}],
         "DeleteMarkers": [{"Key": KEY, "VersionId": "marker"}]},
        {"Versions": [{"Key": KEY, "VersionId": "new"}]},
    ]
    client.delete_objects.return_value = {}
    with patch.object(storage, "_client", return_value=client), \
         patch.object(storage, "_bucket", return_value="synthetic-bucket"):
        storage.delete_all_versions(KEY)
    deleted = client.delete_objects.call_args.kwargs["Delete"]["Objects"]
    assert {item["VersionId"] for item in deleted} == {"old", "marker", "new"}
    assert all(item["Key"] == KEY for item in deleted)


def test_resolve_delete_and_preview_require_developer():
    async def denied(_request):
        raise HTTPException(403, "Developer access is required")

    async def run():
        from fastapi import FastAPI
        app = FastAPI()
        app.include_router(staff_issues.router)
        with patch.object(staff_issues, "require_developer", side_effect=denied), \
             patch.object(staff_issues.store, "set_status") as status, \
             patch.object(staff_issues.store, "begin_delete") as deletion, \
             patch.object(staff_issues.preview, "prepare") as prepared:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                assert (await client.patch(f"/api/staff/prebooking-issues/{ISSUE}/status",
                                           json={"status": "resolved"})).status_code == 403
                assert (await client.delete(f"/api/staff/prebooking-issues/{ISSUE}")).status_code == 403
                assert (await client.get(f"/api/staff/prebooking-issues/{ISSUE}/files/{FILE}/preview")).status_code == 403
            status.assert_not_called()
            deletion.assert_not_called()
            prepared.assert_not_called()
    asyncio.run(run())


def test_case_actions_keep_case_when_s3_delete_fails():
    async def reviewer(_request):
        return ACTOR

    async def run():
        from fastapi import FastAPI
        app = FastAPI()
        app.include_router(staff_issues.router)
        with patch.object(staff_issues, "require_developer", side_effect=reviewer), \
             patch.object(staff_issues, "issue_actor", return_value=(ACTOR, REPORT)), \
             patch.object(staff_issues.store, "set_status", return_value={"id": ISSUE, "status": "resolved", "resolved_at": "2026-01-01T00:00:00Z"}) as status, \
             patch.object(staff_issues.store, "begin_delete", return_value=[{"object_key": KEY}]), \
             patch.object(storage, "delete_all_versions", side_effect=[RuntimeError("synthetic failure"), None]) as files, \
             patch.object(staff_issues.store, "finish_delete") as finished:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                resolved = await client.patch(f"/api/staff/prebooking-issues/{ISSUE}/status", json={"status": "resolved"})
                assert resolved.status_code == 200
                assert resolved.json()["status"] == "resolved"
                status.assert_called_once_with(ISSUE, "resolved", ACTOR["id"])
                assert (await client.delete(f"/api/staff/prebooking-issues/{ISSUE}")).status_code == 503
                finished.assert_not_called()
                assert (await client.delete(f"/api/staff/prebooking-issues/{ISSUE}")).status_code == 204
                finished.assert_called_once_with(ISSUE)
                assert files.call_count == 2
    asyncio.run(run())


def test_pdf_preview_is_inline_and_private():
    async def reviewer(_request):
        return ACTOR

    async def run():
        from fastapi import FastAPI
        app = FastAPI()
        app.include_router(staff_issues.router)
        with patch.object(staff_issues, "require_developer", side_effect=reviewer), \
             patch.object(staff_issues.store, "detail", return_value=REPORT), \
             patch.object(staff_issues.store, "get_file", return_value=ITEM), \
             patch.object(storage, "open_file", return_value=BytesIO(b"%PDF-synthetic")):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get(f"/api/staff/prebooking-issues/{ISSUE}/files/{FILE}/preview")
                assert response.status_code == 200
                assert response.content == b"%PDF-synthetic"
                assert response.headers["content-disposition"] == "inline"
                assert response.headers["cache-control"] == "no-store"
                assert response.headers["x-frame-options"] == "SAMEORIGIN"
    asyncio.run(run())


def test_office_preview_converts_word_and_excel_to_pdf():
    if not shutil.which("libreoffice"):
        pytest.skip("LibreOffice is not installed in this test runner")
    Document = pytest.importorskip("docx").Document
    Workbook = pytest.importorskip("openpyxl").Workbook
    documents = []
    word = BytesIO()
    doc = Document()
    doc.add_paragraph("Synthetic issue document")
    doc.save(word)
    documents.append(("example.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", word.getvalue()))
    sheet = BytesIO()
    book = Workbook()
    book.active["A1"] = "Synthetic issue sheet"
    book.save(sheet)
    documents.append(("example.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", sheet.getvalue()))
    for name, content_type, data in documents:
        with patch.object(storage, "open_file", return_value=BytesIO(data)):
            temporary, path, output_type = preview.prepare({"filename": name, "content_type": content_type, "object_key": KEY})
        try:
            assert output_type == "application/pdf"
            assert Path(path).read_bytes().startswith(b"%PDF-")
        finally:
            temporary.cleanup()
