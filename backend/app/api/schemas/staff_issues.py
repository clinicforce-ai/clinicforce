"""Request and response contracts for issue reports and conversations."""

from pathlib import PurePath
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core import prebooking_issue_storage as storage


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

    for_update: bool = Field(default=False, description="Stage an attachment for a new comment on a pending issue.")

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


class IssueFileSummary(BaseModel):
    id: UUID
    filename: str
    content_type: str
    size_bytes: int


class IssueUpdate(BaseModel):
    body: str = Field(default="", max_length=10_000, description="Comment text. May be empty when attaching files.")
    file_ids: list[UUID] = Field(default_factory=list, description="Ready comment attachments uploaded by the signed-in author for this issue.")
    comment_id: UUID | None = Field(default=None, description="Optional client-generated UUID for safe retry of the same comment.")

    @field_validator("body")
    @classmethod
    def clean_body(cls, value: str) -> str:
        return IssueCreate.clean(value) if value.strip() else ""

    @model_validator(mode="after")
    def require_content(self):
        if not self.body and not self.file_ids:
            raise ValueError("Enter a comment or attach a file.")
        if len(set(self.file_ids)) != len(self.file_ids):
            raise ValueError("Include each attachment only once.")
        return self


class IssueUpdateSummary(BaseModel):
    id: UUID
    body: str
    created_at: str
    author_name: str
    author_role: Literal["staff", "developer"] = "staff"
    files: list[IssueFileSummary] = Field(default_factory=list)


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


class IssueDetail(IssueSummary):
    practice_id: str
    files: list[IssueFileSummary]
    file_count: int
    page: int
    updates: list[IssueUpdateSummary] = Field(default_factory=list)
