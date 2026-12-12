"""Staff issue reports for the unsaved pre-booking screen."""

from __future__ import annotations

import re
from html import escape
from pathlib import PurePath
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from app.api.routers import staff as _staff
from app.core import clinic_email
from app.core import prebooking_issue_email as mail
from app.core import prebooking_issue_storage as storage
from app.core import prebooking_issue_store as store


router = _staff.router
TYPES = {
    ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
    ".bmp": "image/bmp", ".tif": "image/tiff", ".tiff": "image/tiff",
    ".heic": "image/heic", ".heif": "image/heif",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel", ".doc": "application/msword",
}


class IssueCreate(BaseModel):
    subject: str = Field(min_length=1, max_length=200, description="Short issue title; used in the notification subject.")
    description: str = Field(min_length=1, max_length=10_000, description="What happened and what staff expected.")

    @field_validator("subject", "description")
    @classmethod
    def clean(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(char) < 32 and char not in "\n\t" for char in value):
            raise ValueError("Enter text without control characters.")
        return value

    @field_validator("subject")
    @classmethod
    def subject_one_line(cls, value: str) -> str:
        if "\n" in value or "\r" in value:
            raise ValueError("Use one line for the subject.")
        return value


class IssueFileCreate(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    size_bytes: int = Field(gt=0, le=5_000_000_000_000,
                            description="Original file byte count. No page-count limit; S3 multipart size rules apply.")

    @field_validator("filename")
    @classmethod
    def safe_filename(cls, value: str) -> str:
        if (value != PurePath(value).name or "/" in value or "\\" in value
                or any(ord(char) < 32 for char in value)):
            raise ValueError("Use a plain filename.")
        if PurePath(value).suffix.lower() not in TYPES:
            raise ValueError("Choose a PDF, image, Excel sheet or Word document.")
        return value


class UploadedPart(BaseModel):
    part_number: int = Field(ge=1, le=storage.MAX_PARTS)
    etag: str = Field(min_length=1, max_length=100)

    @field_validator("etag")
    @classmethod
    def valid_etag(cls, value: str) -> str:
        digest = value.strip('"')
        if not re.fullmatch(r"[a-fA-F0-9]{32}(?:-\d+)?", digest):
            raise ValueError("Invalid upload part identifier.")
        return f'"{digest}"'


class CompleteFile(BaseModel):
    parts: list[UploadedPart]


class IssueDraftResponse(BaseModel):
    id: UUID
    status: Literal["draft"]


class IssueFileStartResponse(BaseModel):
    id: UUID
    part_size: int
    part_count: int


class IssuePartUrlResponse(BaseModel):
    url: str


class IssueFileReadyResponse(BaseModel):
    id: UUID
    status: Literal["ready"]


class IssueSubmitResponse(BaseModel):
    id: UUID
    status: Literal["sending", "sent", "email_unconfirmed"]
    message: str | None = None


def _report(issue_id: UUID, practice_id: str) -> dict:
    report = store.get(str(issue_id), practice_id)
    if not report:
        raise HTTPException(404, "Issue report not found.")
    return report


def _file(issue_id: UUID, file_id: UUID) -> dict:
    item = store.get_file(str(issue_id), str(file_id))
    if not item:
        raise HTTPException(404, "Issue file not found.")
    return item


def _creator_only(report: dict, staff: dict) -> None:
    if report["created_by"] != staff["id"]:
        raise HTTPException(404, "Issue report not found.")


@router.post("/prebooking-issues", status_code=201, response_model=IssueDraftResponse,
    description="Start a staff-only, practice-scoped pre-booking issue. The authenticated staff account must have a valid login email for the report Reply-To. This creates a draft issue, not a patient or estimate record. No email is sent until submit.")
async def create_issue(value: IssueCreate, request: Request):
    staff = await _staff.require_staff(request)
    try:
        clinic_email._address(str(staff.get("username") or ""))
    except ValueError:
        raise HTTPException(422, "A staff account email is required to report an issue.") from None
    if not mail.configured():
        raise HTTPException(503, "Issue reporting is not configured for this deployment.")
    report = await run_in_threadpool(store.create, staff["practice_id"], staff["id"],
                                     value.subject, value.description)
    return JSONResponse({"id": report["id"], "status": "draft"}, status_code=201, headers=_staff.NO_STORE)


@router.post("/prebooking-issues/{issue_id}/files", status_code=201, response_model=IssueFileStartResponse,
    description="Create one private S3 multipart upload for a PDF, image, Excel sheet or Word document. There is no file-count or page-count application limit.")
async def create_issue_file(issue_id: UUID, value: IssueFileCreate, request: Request):
    staff = await _staff.require_staff(request)
    _creator_only(_report(issue_id, staff["practice_id"]), staff)
    item = await run_in_threadpool(store.add_file, str(issue_id), staff["practice_id"],
                                   value.filename, TYPES[PurePath(value.filename).suffix.lower()], value.size_bytes)
    if not item:
        raise HTTPException(409, "This issue has already been submitted.")
    upload_id = None
    try:
        upload_id = await run_in_threadpool(storage.start, item["object_key"], item["content_type"])
        await run_in_threadpool(store.set_upload, item["id"], upload_id)
    except Exception:
        if upload_id:
            try:
                await run_in_threadpool(storage.abort, item["object_key"], upload_id)
            except Exception:
                pass  # Bucket lifecycle aborts incomplete uploads after one day.
        await run_in_threadpool(store.set_file_status, item["id"], "failed")
        raise HTTPException(503, "File upload could not start. Submit a new report or try again.") from None
    return JSONResponse({"id": item["id"], "part_size": storage.part_size(value.size_bytes),
                         "part_count": storage.part_count(value.size_bytes)}, status_code=201, headers=_staff.NO_STORE)


@router.post("/prebooking-issues/{issue_id}/files/{file_id}/parts/{part_number}", response_model=IssuePartUrlResponse,
    description="Return a short-lived URL for one numbered S3 upload part. The URL is scoped to this issue file.")
async def sign_issue_part(issue_id: UUID, file_id: UUID, part_number: int, request: Request):
    staff = await _staff.require_staff(request)
    report = await run_in_threadpool(_report, issue_id, staff["practice_id"])
    _creator_only(report, staff)
    item = await run_in_threadpool(_file, issue_id, file_id)
    if report["status"] != "draft" or item["status"] != "uploading":
        raise HTTPException(409, "This file is not accepting upload parts.")
    if not 1 <= part_number <= storage.part_count(item["size_bytes"]):
        raise HTTPException(422, "Invalid upload part number.")
    url = await run_in_threadpool(storage.sign_part, item["object_key"], item["upload_id"], part_number)
    return JSONResponse({"url": url}, headers=_staff.NO_STORE)


@router.post("/prebooking-issues/{issue_id}/files/{file_id}/complete", response_model=IssueFileReadyResponse,
    description="Complete a multipart file after every part has uploaded, verify byte length and file signature, and mark it ready for issue submission.")
async def complete_issue_file(issue_id: UUID, file_id: UUID, value: CompleteFile, request: Request):
    staff = await _staff.require_staff(request)
    report = await run_in_threadpool(_report, issue_id, staff["practice_id"])
    _creator_only(report, staff)
    item = await run_in_threadpool(_file, issue_id, file_id)
    if report["status"] != "draft" or item["status"] != "uploading":
        raise HTTPException(409, "This file cannot be completed.")
    expected = storage.part_count(item["size_bytes"])
    if len(value.parts) != expected or [part.part_number for part in value.parts] != list(range(1, expected + 1)):
        raise HTTPException(422, "Every upload part must be supplied in order.")
    parts = [{"PartNumber": part.part_number, "ETag": part.etag} for part in value.parts]
    try:
        await run_in_threadpool(storage.complete, item["object_key"], item["upload_id"], parts, item["size_bytes"])
        valid = await run_in_threadpool(storage.signature_ok, item["object_key"], item["content_type"])
    except ValueError as error:
        await run_in_threadpool(store.set_file_status, item["id"], "failed")
        raise HTTPException(422, str(error)) from None
    except Exception:
        raise HTTPException(503, "File verification was interrupted. Contact support with the issue reference.") from None
    if not valid:
        await run_in_threadpool(storage.delete, item["object_key"])
        await run_in_threadpool(store.set_file_status, item["id"], "failed")
        raise HTTPException(422, "The file content does not match its type. Add the correct file.")
    await run_in_threadpool(store.set_file_status, item["id"], "ready")
    return JSONResponse({"id": item["id"], "status": "ready"}, headers=_staff.NO_STORE)


@router.post("/prebooking-issues/{issue_id}/submit", response_model=IssueSubmitResponse,
    description="Submit the authenticated creator's completed report and send one SES email to the configured owner mailbox. The verified clinic sender is From, the creator's staff login email is Reply-To, and their name/email appear in the body. Attach files that fit the email budget; include staff-authenticated download links for every file. An uncertain send is saved as email_unconfirmed and is never retried automatically.")
async def submit_issue(issue_id: UUID, request: Request):
    staff = await _staff.require_staff(request)
    report = await run_in_threadpool(_report, issue_id, staff["practice_id"])
    _creator_only(report, staff)
    if report["status"] != "draft":
        code = 200 if report["status"] == "sent" else 202
        return JSONResponse({"id": report["id"], "status": report["status"]}, status_code=code, headers=_staff.NO_STORE)
    try:
        claim = await run_in_threadpool(store.claim_send, str(issue_id), staff["practice_id"])
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    if not claim:
        raise HTTPException(409, "This issue is already being submitted.")
    report, files = claim
    try:
        message_id = await run_in_threadpool(mail.send, report, files)
    except Exception:
        await run_in_threadpool(store.finish_send, report["id"], None)
        return JSONResponse({"id": report["id"], "status": "email_unconfirmed",
            "message": "Issue saved, but email delivery could not be confirmed. Contact support with this reference."},
            status_code=202, headers=_staff.NO_STORE)
    await run_in_threadpool(store.finish_send, report["id"], message_id)
    return JSONResponse({"id": report["id"], "status": "sent",
        "message": "Issue submitted. The email service accepted the notification."}, headers=_staff.NO_STORE)


@router.get("/prebooking-issues/{issue_id}/files/{file_id}/download",
    description="Download one report file after staff sign-in and practice ownership verification.")
async def download_issue_file(issue_id: UUID, file_id: UUID, request: Request):
    staff = await _staff.require_staff(request)
    await run_in_threadpool(_report, issue_id, staff["practice_id"])
    item = await run_in_threadpool(_file, issue_id, file_id)
    if item["status"] != "ready":
        raise HTTPException(404, "Issue file not found.")
    try:
        body = await run_in_threadpool(storage.open_file, item["object_key"])
    except Exception:
        raise HTTPException(503, "Issue file is temporarily unavailable.") from None

    def chunks():
        try:
            while chunk := body.read(1024 * 1024):
                yield chunk
        finally:
            body.close()

    ascii_name = item["filename"].encode("ascii", "ignore").decode().replace('"', "_") or "issue-file"
    return StreamingResponse(chunks(), media_type=item["content_type"],
        headers={**_staff.NO_STORE, "X-Content-Type-Options": "nosniff",
                 "Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(item["filename"])}'})


@router.get("/prebooking-issues/{issue_id}/view", response_class=HTMLResponse,
    description="Show a paginated list of all report files after staff sign-in and practice ownership verification. Email notifications link here when the file list is long.")
async def view_issue(issue_id: UUID, request: Request, page: int = Query(default=1, ge=1)):
    staff = await _staff.require_staff(request)
    report = await run_in_threadpool(_report, issue_id, staff["practice_id"])
    total, items = await run_in_threadpool(store.files_page, str(issue_id), page)
    root = f"/api/staff/prebooking-issues/{issue_id}"
    entries = "".join(
        f'<li><a href="{root}/files/{item["id"]}/download">{escape(item["filename"])}</a> '
        f'<small>({item["size_bytes"]:,} bytes)</small></li>' for item in items)
    previous = f'<a href="{root}/view?page={page - 1}">Previous</a>' if page > 1 else ""
    following = f'<a href="{root}/view?page={page + 1}">Next</a>' if page * 100 < total else ""
    html = ("""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport"
        content="width=device-width, initial-scale=1"><title>Pre-booking issue files</title>
        <style>body{font:16px/1.5 system-ui;max-width:760px;margin:2rem auto;padding:0 1rem;color:#10233f}
        h1{font-size:1.6rem}a{color:#164a9e}li{padding:.5rem 0}nav{display:flex;gap:1rem}
        pre{white-space:pre-wrap;overflow-wrap:anywhere}small{color:#52637b}</style></head><body>"""
        f"<h1>{escape(report['subject'])}</h1><p>Issue reference: {issue_id}</p>"
        f"<pre>{escape(report['description'])}</pre><h2>Files ({total})</h2>"
        f"<ul>{entries}</ul><nav>{previous}{following}</nav></body></html>")
    return HTMLResponse(html, headers={**_staff.NO_STORE,
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'",
        "X-Content-Type-Options": "nosniff"})
