"""Staff issue reports for pre-booking and completed patient visits."""

from __future__ import annotations

import re
from html import escape
from pathlib import PurePath
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import HTTPException, Query, Request
from starlette.background import BackgroundTask
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from app.api.routers import staff as _staff
from app.core import prebooking_issue_storage as storage
from app.core import prebooking_issue_store as store
from app.core import prebooking_issue_preview as preview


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
    subject: str = Field(min_length=1, max_length=200, description="Short issue title shown in the developer inbox.")
    description: str = Field(min_length=1, max_length=10_000, description="What happened and what staff expected.")
    patient_id: str | None = Field(default=None, max_length=200, description="Optional confirmed clinic patient ID for a profile or completed-visit report. Patient identity is verified server-side.")
    appointment_id: str | None = Field(default=None, max_length=200, description="Optional completed eCW appointment ID from this patient's refreshed history; requires patient_id.")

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
    status: Literal["submitted"]
    message: str | None = None


class IssueClinic(BaseModel):
    practice_id: str
    practice_name: str
    issue_count: int


class IssueSummary(BaseModel):
    id: UUID
    subject: str
    description: str
    created_at: str
    submitted_at: str
    reporter_name: str
    reporter_login: str
    status: Literal["submitted", "resolved", "deleting"]
    resolved_at: str | None = None
    patient_name: str | None = None
    account_number: str | None = None
    visit_at: str | None = None


class IssueUpdate(BaseModel):
    body: str = Field(min_length=1, max_length=10_000, description="Additional information appended to a reopened issue; the original report is preserved.")

    @field_validator("body")
    @classmethod
    def clean_body(cls, value: str) -> str:
        return IssueCreate.clean(value)


class IssueUpdateSummary(BaseModel):
    id: UUID
    body: str
    created_at: str
    author_name: str


class IssueStatusChange(BaseModel):
    status: Literal["submitted", "resolved"] = Field(
        description="Use resolved to close a case, or submitted to reopen it.")


class IssueStatusResponse(BaseModel):
    id: UUID
    status: Literal["submitted", "resolved"]
    resolved_at: str | None = None


class IssueListResponse(BaseModel):
    total: int
    page: int
    issues: list[IssueSummary]


class IssueFileSummary(BaseModel):
    id: UUID
    filename: str
    content_type: str
    size_bytes: int


class IssueDetail(IssueSummary):
    practice_id: str
    files: list[IssueFileSummary]
    file_count: int
    page: int
    updates: list[IssueUpdateSummary] = Field(default_factory=list)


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


async def require_developer(request: Request) -> dict:
    _staff.check_origin(request)
    actor = await run_in_threadpool(_staff.staff_store.get_session,
                                    request.cookies.get(_staff.STAFF_COOKIE, ""))
    if not actor:
        raise HTTPException(401, "Sign in to review issue reports")
    if actor["role"] != "developer":
        raise HTTPException(403, "Developer access is required")
    return actor


async def issue_actor(request: Request, issue_id: UUID) -> tuple[dict, dict]:
    _staff.check_origin(request)
    actor = await run_in_threadpool(_staff.staff_store.get_session,
                                    request.cookies.get(_staff.STAFF_COOKIE, ""))
    if not actor:
        raise HTTPException(401, "Sign in to review issue reports")
    report = await run_in_threadpool(store.detail, str(issue_id))
    if not report or (actor["role"] != "developer" and
                      (report["practice_id"] != actor["practice_id"] or report["created_by"] != actor["id"])):
        raise HTTPException(404, "Issue report not found.")
    return actor, report


@router.post("/prebooking-issues", status_code=201, response_model=IssueDraftResponse,
    description="Start a staff issue. An optional patient ID links a confirmed clinic profile; an appointment ID additionally requires a completed eCW visit in the refreshed cache. Patient name, account number and any visit time are copied server-side. The browser may upload its automatically captured page PDF through the file routes. Submission saves the issue in the creator's list and developer inbox; no email is sent.")
async def create_issue(value: IssueCreate, request: Request):
    staff = await _staff.require_staff(request)
    patient_name = account_number = visit_at = None
    if value.appointment_id and not value.patient_id:
        raise HTTPException(422, "Choose a patient for the completed appointment.")
    if value.patient_id:
        patient = await run_in_threadpool(_staff.staff_store.get_patient, value.patient_id, staff["practice_id"])
        if not patient or patient.get("identity_status") != "confirmed":
            raise HTTPException(404, "Clinic patient not found.")
        patient_name = " ".join((patient["given_name"], patient["family_name"]))
        account_number = patient.get("ecw_account_number")
        if value.appointment_id:
            visits = patient.get("ecw_visit_cache") or []
            visit = next((item for item in visits if str(item.get("appointment_id")) == value.appointment_id
                          and str(item.get("status") or "").casefold() in {"finished", "completed"}), None)
            if not visit:
                raise HTTPException(422, "Refresh appointment history and choose a completed eCW visit.")
            visit_at = visit.get("start") or visit.get("date")
    report = await run_in_threadpool(store.create, staff["practice_id"], staff["id"],
                                     value.subject, value.description, patient_name, account_number, visit_at)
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
    description="Atomically submit the authenticated creator's report once all files are ready. Returns a unique case ID. The report becomes visible in the developer inbox; no email is sent.")
async def submit_issue(issue_id: UUID, request: Request):
    staff = await _staff.require_staff(request)
    report = await run_in_threadpool(_report, issue_id, staff["practice_id"])
    _creator_only(report, staff)
    try:
        submitted = await run_in_threadpool(store.submit, str(issue_id), staff["practice_id"])
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    if not submitted:
        raise HTTPException(404, "Issue report not found.")
    return JSONResponse({"id": submitted["id"], "status": "submitted",
        "message": "Issue submitted for ClinicForce review."}, headers=_staff.NO_STORE)


@router.get("/prebooking-issues/clinics", response_model=list[IssueClinic],
    description="List clinics and issue counts, including open and resolved cases, for the developer reviewer only. No patient or estimate data is returned.")
async def issue_clinics(request: Request):
    await require_developer(request)
    return JSONResponse(await run_in_threadpool(store.clinics), headers=_staff.NO_STORE)


@router.get("/prebooking-issues/mine", response_model=IssueListResponse,
    description="Page through the signed-in staff member's submitted, resolved and deletion-pending reports. Other staff members' reports and drafts are excluded.")
async def my_issues(request: Request, page: int = Query(default=1, ge=1)):
    actor = await _staff.require_staff(request)
    total, issues = await run_in_threadpool(store.list_mine, actor["practice_id"], actor["id"], page)
    return JSONResponse({"total": total, "page": page, "issues": issues}, headers=_staff.NO_STORE)


@router.get("/prebooking-issues", response_model=IssueListResponse,
    description="Page through submitted, resolved or deleting issues for one selected clinic. Developer reviewer only; drafts are excluded.")
async def list_issues(request: Request, practice_id: str = Query(min_length=1), page: int = Query(default=1, ge=1)):
    await require_developer(request)
    if len(practice_id) > 200:
        raise HTTPException(422, "Invalid clinic identifier.")
    total, issues = await run_in_threadpool(store.list_submitted, practice_id, page)
    return JSONResponse({"total": total, "page": page, "issues": issues}, headers=_staff.NO_STORE)


@router.get("/prebooking-issues/{issue_id}", response_model=IssueDetail,
    description="Return a report to its staff creator or developer reviewer, including visit context, separately labeled later updates and paginated attachment metadata.")
async def issue_detail(issue_id: UUID, request: Request, page: int = Query(default=1, ge=1)):
    _, report = await issue_actor(request, issue_id)
    total, files = await run_in_threadpool(store.files_page, str(issue_id), page)
    updates = await run_in_threadpool(store.updates, str(issue_id))
    return JSONResponse({**{key: value for key, value in report.items() if key != "created_by"},
                         "file_count": total, "page": page, "files": files,
                         "updates": updates}, headers=_staff.NO_STORE)


@router.post("/prebooking-issues/{issue_id}/updates", status_code=201,
    response_model=IssueUpdateSummary,
    description="Append clearly separated new information to a pending report. Only its original staff creator may add updates; resolved cases must first be reopened.")
async def add_issue_update(issue_id: UUID, value: IssueUpdate, request: Request):
    actor = await _staff.require_staff(request)
    report = await run_in_threadpool(store.detail, str(issue_id))
    if not report or report["practice_id"] != actor["practice_id"] or report["created_by"] != actor["id"]:
        raise HTTPException(404, "Issue report not found.")
    added = await run_in_threadpool(store.add_update, str(issue_id), actor["practice_id"], actor["id"], value.body.strip())
    if not added:
        raise HTTPException(409, "Reopen this issue before adding information.")
    return JSONResponse({**added, "author_name": actor["display_name"]}, status_code=201, headers=_staff.NO_STORE)


@router.patch("/prebooking-issues/{issue_id}/status", response_model=IssueStatusResponse,
    description="The developer reviewer or report creator can resolve or reopen a case. Reopened cases are pending and can receive staff updates. Deleting cases cannot change status.")
async def change_issue_status(issue_id: UUID, value: IssueStatusChange, request: Request):
    actor, _ = await issue_actor(request, issue_id)
    updated = await run_in_threadpool(store.set_status, str(issue_id), value.status, actor["id"])
    if not updated:
        raise HTTPException(404, "Issue report not found or being deleted.")
    return JSONResponse(updated, headers=_staff.NO_STORE)


@router.delete("/prebooking-issues/{issue_id}", status_code=204,
    description="The developer reviewer or report creator can permanently delete a case and every S3 version of its files. Storage failure leaves it visible as deleting for retry.")
async def delete_issue(issue_id: UUID, request: Request):
    await issue_actor(request, issue_id)
    files = await run_in_threadpool(store.begin_delete, str(issue_id))
    if files is None:
        raise HTTPException(404, "Issue report not found.")
    try:
        for item in files:
            await run_in_threadpool(storage.delete_all_versions, item["object_key"])
    except Exception:
        raise HTTPException(503, "File deletion was interrupted. Retry Delete issue.") from None
    await run_in_threadpool(store.finish_delete, str(issue_id))
    return Response(status_code=204, headers=_staff.NO_STORE)


@router.get("/prebooking-issues/{issue_id}/files/{file_id}/download",
    description="Download one report file after same-clinic staff or developer reviewer authorization. File keys remain private in S3.")
async def download_issue_file(issue_id: UUID, file_id: UUID, request: Request):
    _staff.check_origin(request)
    actor = await run_in_threadpool(_staff.staff_store.get_session, request.cookies.get(_staff.STAFF_COOKIE, ""))
    if not actor:
        raise HTTPException(401, "Sign in to download issue files")
    report = await run_in_threadpool(store.detail, str(issue_id))
    if not report or (actor["role"] != "developer" and report["practice_id"] != actor["practice_id"]):
        raise HTTPException(404, "Issue report not found.")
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


@router.get("/prebooking-issues/{issue_id}/files/{file_id}/preview",
    description="Developer reviewer only: show the private attachment inline. PDF and browser images display directly; Word, Excel, TIFF and HEIF are converted locally to PDF. No third-party viewer receives the file.")
async def preview_issue_file(issue_id: UUID, file_id: UUID, request: Request):
    await require_developer(request)
    report = await run_in_threadpool(store.detail, str(issue_id))
    if not report:
        raise HTTPException(404, "Issue report not found.")
    item = await run_in_threadpool(_file, issue_id, file_id)
    if item["status"] != "ready":
        raise HTTPException(404, "Issue file not found.")
    try:
        temporary, path, media_type = await run_in_threadpool(preview.prepare, item)
    except Exception:
        raise HTTPException(503, "Preview unavailable. Try downloading the original file.") from None
    return FileResponse(path, media_type=media_type, background=BackgroundTask(temporary.cleanup),
        headers={**_staff.NO_STORE, "X-Content-Type-Options": "nosniff",
                 "Content-Disposition": "inline", "X-Frame-Options": "SAMEORIGIN",
                 "Content-Security-Policy": "default-src 'none'; frame-ancestors 'self'"})


@router.get("/prebooking-issues/{issue_id}/view", response_class=HTMLResponse,
    description="Show submitted case files after same-clinic staff or developer reviewer authorization.")
async def view_issue(issue_id: UUID, request: Request, page: int = Query(default=1, ge=1)):
    _staff.check_origin(request)
    actor = await run_in_threadpool(_staff.staff_store.get_session, request.cookies.get(_staff.STAFF_COOKIE, ""))
    if not actor:
        raise HTTPException(401, "Sign in to view issue files")
    report = await run_in_threadpool(store.detail, str(issue_id))
    if not report or (actor["role"] != "developer" and report["practice_id"] != actor["practice_id"]):
        raise HTTPException(404, "Issue report not found.")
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
