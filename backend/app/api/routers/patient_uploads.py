"""Account-free, write-only insurance submissions and authenticated clinic link management."""

import asyncio
import logging
import os
from datetime import date
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Path as ApiPath, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.api.routers import staff
from app.api.settings import MAX_INSURANCE_CARD_BYTES, PUBLIC_BASE_URL
from app.core import clinic_card_email, clinic_gmail, clinic_email, clinic_store, intake_links_store as links, object_store, staff_store
from app.core.request_address import request_address
from app.api.schemas.prebooking import PrebookingEstimateResponse
from app.core import prebooking_card_resume_store
from app.insurance import ecw_backend, patient_card_extraction, v1_sources


router = APIRouter(tags=["patient insurance upload"])
ClinicNpi = Annotated[str, ApiPath(min_length=10, max_length=10, pattern=r"^\d{10}$")]
LegacyClinicCode = Annotated[str, ApiPath(min_length=2, max_length=80, pattern=r"^[a-z0-9][a-z0-9-]*$")]
UploadCode = Annotated[str, ApiPath(min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]{43}$")]
HEADERS = {**staff.NO_STORE, "Referrer-Policy": "no-referrer"}

class Start(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    npi: str = Field(min_length=10, max_length=10, pattern=r"^\d{10}$")

class Create(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    patient_id: str | None = Field(default=None, min_length=1, max_length=100)
    intake_id: str | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def single_target(self):
        if self.patient_id and self.intake_id:
            raise ValueError("Choose one patient or intake for this request")
        return self

class CardFieldSuggestions(BaseModel):
    given_name: str | None = None
    family_name: str | None = None
    birth_date: str | None = None
    member_id: str | None = None
    member_name: str | None = None

class LinkMetadata(BaseModel):
    clinic_name: str
    expires_at: str
    status: str
    patient_specific: bool
    prebooking: bool = False
    fields: CardFieldSuggestions = Field(description="Existing clinic fields for a private patient link; empty for a generic or received link.")

class CardReadResult(BaseModel):
    fields: CardFieldSuggestions = Field(description="Available patient identity and member ID from the clinic record and card PDF/image.")

class EmailCardRequest(BaseModel):
    """One staff click and one email attempt; reuse the same key after a timeout."""
    model_config = ConfigDict(extra="forbid")
    request_id: UUID = Field(description="Client-generated idempotency UUID for this click. Reusing it never sends a second email.")

class PrebookingCardRequest(EmailCardRequest):
    recipient: str | None = Field(default=None, max_length=254, description='Caller-confirmed email for a new patient without an NMCT eCW record.')
    intake_id: str | None = Field(default=None, max_length=100, description='Automatically matched eCW intake whose current Patient email is re-read.')

    @model_validator(mode='after')
    def one_source(self):
        if bool(self.recipient) == bool(self.intake_id):
            raise ValueError('Provide either a caller-confirmed email or an eCW intake')
        return self

class CardEmailResult(BaseModel):
    status: Literal['accepted', 'unknown', 'failed', 'sending'] = Field(description='Accepted means the provider accepted the message, not inbox delivery. Check Gmail Sent or SES activity before retrying an unknown result.')
    recipient: str | None = None
    link_id: str | None = None
    detail: str

async def call(function, *args, **kwargs):
    try:
        return await run_in_threadpool(function, *args, **kwargs)
    except links.UploadLinkError as exc:
        raise HTTPException(exc.status, str(exc), headers=HEADERS) from None

async def clinic(npi: str) -> dict:
    value = await run_in_threadpool(clinic_store.get_public_clinic, npi)
    if not value:
        raise HTTPException(404, "Clinic not found. Check the 10-digit NPI or contact the clinic.", headers=HEADERS)
    return value

async def prepared_cards(files: list[UploadFile]) -> list[tuple[str, bytes, str]]:
    if not 1 <= len(files) <= 2:
        raise HTTPException(422, "Upload one or two card files, with at most two pages in total.", headers=HEADERS)
    prepared, pages = [], 0
    for file in files:
        content = await file.read(MAX_INSURANCE_CARD_BYTES + 1)
        if len(content) > MAX_INSURANCE_CARD_BYTES:
            raise HTTPException(413, "Each insurance card file must be 10 MB or smaller.", headers=HEADERS)
        content_type, count = await run_in_threadpool(staff.inspect_file, content)
        pages += count
        if pages > 2:
            raise HTTPException(422, "Upload at most two insurance card pages in total.", headers=HEADERS)
        prepared.append((Path(file.filename or "insurance-card").name[:200], content, content_type))
    return prepared


def card_fields(prepared: list[tuple[str, bytes, str]], needed: set[str] | None = None) -> dict:
    fields = patient_card_extraction.read_identity([content for _, content, _ in prepared], needed)
    if fields.get("given_name") and fields.get("family_name"):
        fields["member_name"] = f"{fields['given_name']} {fields['family_name']}"
    return fields


def read_submitted_card(link_id: str, practice_id: str, prepared: list[tuple[str, bytes, str]]) -> None:
    try:
        extracted, evidence, counts = v1_sources.read_card_fields([content for _, content, _ in prepared])
        links.save_submitted_card_ocr(link_id, practice_id, extracted, evidence, counts)
    except Exception:
        logging.getLogger(__name__).warning("Automatic OCR unavailable for a saved patient card upload")


def public_link(row: dict) -> dict:
    return {"id": row["id"], "npi": row["clinic_code"], "patient_id": row["expected_patient_id"],
            "status": "expired" if row["status"] == "pending" and row["expires_at"] <= staff_store.now() else row["status"],
            "created_at": row["created_at"], "expires_at": row["expires_at"], "submitted_at": row["submitted_at"], "intake_id": row["intake_id"]}


def created(row: dict, code: str, *, for_staff: bool = False) -> dict:
    return {**({"id": row["id"]} if for_staff else {}), "upload_code": code,
            "url": f"{PUBLIC_BASE_URL.rstrip('/')}/{row['clinic_code']}/{code}",
            "clinic": {"npi": row["clinic_code"], "name": row["clinic_name"]}, "expires_at": row["expires_at"]}


@router.get("/api/insurance-upload/clinics/{npi}")
async def get_clinic(npi: ClinicNpi):
    value = await clinic(npi)
    return JSONResponse({"clinic": {"npi": value["npi"], "name": value["name"]}}, headers=HEADERS)


@router.post("/api/insurance-upload/start")
async def start(body: Start, request: Request):
    staff.check_origin(request)
    value = await clinic(body.npi)
    await call(links.check_rate, request_address(request), value["id"], "start")
    row, code = await call(links.create_link, value)
    return JSONResponse(created(row, code), status_code=201, headers=HEADERS)


@router.post("/api/staff/upload-links")
async def create_link(body: Create, request: Request):
    actor = await staff.require_staff(request)
    value = await run_in_threadpool(clinic_store.get_for_practice, actor["practice_id"], actor["practice_name"])
    await call(links.check_rate, actor["id"], actor["practice_id"], "staff-link")
    patient_id = body.patient_id
    if body.intake_id:
        try:
            patient_id = await run_in_threadpool(staff_store.patient_for_intake_request, body.intake_id, actor["practice_id"])
        except LookupError:
            raise HTTPException(404, "Insurance intake not found", headers=HEADERS) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc), headers=HEADERS) from None
    row, code = await call(links.create_link, value, actor, patient_id)
    return JSONResponse(created(row, code, for_staff=True), status_code=201, headers=HEADERS)


@router.post('/api/staff/prebooking/request-insurance-card', response_model=CardEmailResult,
             description='Send one optional insurance-card request from the signed-in staff email through SES. For an automatic unique eCW match, re-read the current Patient email. For a new caller without an NMCT record, staff provide a confirmed email. The one-use upload link needs no appointment; repeated request IDs never resend. A generic upload remains unverified until staff review.')
async def request_prebooking_card(body: PrebookingCardRequest, request: Request):
    actor = await staff.require_staff(request)
    key = str(body.request_id)
    if previous := await _previous_card_request(actor, key, recipient=body.recipient):
        return previous
    try:
        sender = clinic_card_email.staff_sender(actor['username'])
    except clinic_card_email.CardEmailError as exc:
        raise HTTPException(503, str(exc), headers=HEADERS) from None
    if not await run_in_threadpool(clinic_store.allow_action, 'card-email-staff', actor['id'], 20, 3600):
        raise HTTPException(429, 'Too many card requests from this staff account. Try again later.', headers=HEADERS)
    patient_id = None
    if body.intake_id:
        intake = await staff.owned_intake(body.intake_id, actor)
        fields = intake.get('fields') or {}
        if intake.get('source') != 'ecw_lookup' or not all(fields.get(k) for k in ('ecw_patient_id', 'given_name', 'family_name', 'birth_date')):
            raise HTTPException(409, 'No unique eCW Patient is linked to this pre-booking intake.', headers=HEADERS)
        try:
            recipient = await ecw_backend.patient_email_for_card_request({
                'identity_status': 'confirmed', 'ecw_patient_id': fields['ecw_patient_id'],
                'given_name': fields['given_name'], 'family_name': fields['family_name'],
                'birth_date': fields['birth_date'], 'ecw_account_number': fields.get('ecw_account_number')})
        except ecw_backend.EcwBackendError as exc:
            raise HTTPException(409, str(exc), headers=HEADERS) from None
        patient = intake.get('patient') or {}
        if patient.get('identity_status') == 'confirmed' and patient.get('ecw_patient_id') == fields['ecw_patient_id']:
            patient_id = patient['id']
    else:
        try:
            recipient = clinic_email._address(body.recipient or '')
        except ValueError as exc:
            raise HTTPException(422, str(exc), headers=HEADERS) from None
    if not await run_in_threadpool(clinic_store.allow_action, 'card-email-recipient', actor['practice_id'] + ':' + recipient.casefold(), 3, 86400):
        raise HTTPException(429, 'Too many card requests to this address today. Try again later.', headers=HEADERS)
    return await _send_card_request(actor, patient_id, key, sender, recipient, clinic_card_email)


@router.post("/api/staff/patients/{patient_id}/request-insurance-card", response_model=CardEmailResult)
async def request_insurance_card(patient_id: str, body: EmailCardRequest, request: Request):
    """Send a one-use link to the confirmed eCW Patient via configured Workspace Gmail. Missing or ambiguous contact, identity mismatch or disabled Gmail prevents sending. Reusing request_id returns the original state."""
    actor = await staff.require_staff(request)
    patient = await run_in_threadpool(staff_store.get_patient, patient_id, actor['practice_id'])
    if not patient:
        raise HTTPException(404, 'Clinic patient not found.', headers=HEADERS)
    if patient.get('identity_status') != 'confirmed' or not patient.get('ecw_patient_id'):
        raise HTTPException(409, 'Confirm this patient in eCW before emailing a card request.', headers=HEADERS)
    key = str(body.request_id)
    if previous := await _previous_card_request(actor, key, patient_id=patient_id):
        return previous
    try:
        sender = clinic_gmail.sender_for_staff(actor['username'])
    except clinic_gmail.GmailSendError as exc:
        raise HTTPException(503, str(exc), headers=HEADERS) from None
    if not await run_in_threadpool(clinic_store.allow_action, 'card-email-staff', actor['id'], 20, 3600):
        raise HTTPException(429, 'Too many card emails from this staff account. Try again later.', headers=HEADERS)
    if not await run_in_threadpool(clinic_store.allow_action, 'card-email-patient', actor['practice_id'] + ':' + patient_id, 3, 86400):
        raise HTTPException(429, 'Too many card emails for this patient today. Try again later.', headers=HEADERS)
    try:
        recipient = await ecw_backend.patient_email_for_card_request(patient)
    except ecw_backend.EcwBackendError as exc:
        raise HTTPException(409, str(exc), headers=HEADERS) from None
    return await _send_card_request(actor, patient_id, key, sender, recipient, clinic_gmail)

async def _previous_card_request(actor, key, *, recipient=None, patient_id=None):
    previous = await call(links.email_request, actor["practice_id"], key)
    if not previous:
        return None
    if (previous["created_by"] != actor["id"]
            or (recipient and previous["email_recipient"].casefold() != recipient.casefold())
            or (patient_id and previous["expected_patient_id"] != patient_id)):
        raise HTTPException(409, "This request ID was already used.", headers=HEADERS)
    return _existing_email_result(previous)

def _existing_email_result(row):
    return JSONResponse({"status": row["email_status"], "recipient": row["email_recipient"],
                         "link_id": row["id"], "detail": "This request was already processed. No second email was sent."}, headers=HEADERS)

async def _send_card_request(actor, patient_id, key, sender, recipient, provider):
    clinic_value = await run_in_threadpool(clinic_store.get_for_practice, actor['practice_id'], actor['practice_name'])
    row, code = await call(links.create_email_link, clinic_value, actor, patient_id, recipient, key)
    if code is None:
        return _existing_email_result(row)
    service = "Gmail" if provider is clinic_gmail else "SES"
    url = created(row, code, for_staff=True)['url']
    try:
        message_id = await run_in_threadpool(provider.send, sender=sender, recipient=recipient,
                                              clinic_name=clinic_value['name'], link_url=url)
    except (clinic_card_email.CardEmailError, clinic_gmail.GmailSendError) as exc:
        outcome = 'unknown' if exc.uncertain else 'failed'
        await call(links.finish_email_request, row['id'], actor['practice_id'], outcome)
        return JSONResponse({'status': outcome, 'recipient': recipient, 'link_id': row['id'], 'detail': str(exc)},
                            status_code=202 if exc.uncertain else 200, headers=HEADERS)
    except Exception:
        await call(links.finish_email_request, row['id'], actor['practice_id'], 'unknown')
        return JSONResponse({'status': 'unknown', 'recipient': recipient, 'link_id': row['id'],
                             'detail': 'The send result is unknown. Check Gmail Sent or SES activity before trying again.'},
                            status_code=202, headers=HEADERS)
    await call(links.finish_email_request, row['id'], actor['practice_id'], 'accepted', message_id)
    return JSONResponse({'status': 'accepted', 'recipient': recipient, 'link_id': row['id'],
                         'detail': f'{service} accepted the card request. Inbox delivery is not confirmed.'}, headers=HEADERS)


@router.get("/api/staff/patients/dashboard", description=(
    'List practice-owned patients with card availability, verified eCW visit dates, '
    'and per-encounter next-day import/estimate states. Automated eCW identity links '
    'are marked ecw_schedule; manual confirmations are marked staff_confirmed. '
    'An imported patient remains visible if insurance processing is incomplete.'))
async def patient_dashboard(request: Request):
    """List practice-owned patients, card availability, and verified eCW visit dates.

    Cached dates are scoped to the current confirmed eCW link. Refreshing the
    appointment history updates them; an incomplete read retains the old snapshot.
    Card status is received for a saved upload, available for a fresh patient-bound
    eCW preview, not_checked while eCW has no fresh scan, or missing after a
    fresh empty scan (or for an unlinked record). Neither status verifies coverage.
    Next-day processing is reported separately for each saved eCW encounter.
    """
    actor = await staff.require_staff(request)
    dashboard = await run_in_threadpool(staff_store.patient_dashboard, actor["practice_id"])
    dashboard["gmail_available"] = clinic_gmail.configured()
    return JSONResponse(dashboard, headers=HEADERS)


@router.get("/api/staff/upload-links")
async def get_links(request: Request):
    actor = await staff.require_staff(request)
    rows = await call(links.list_links, actor["practice_id"])
    return JSONResponse({"upload_links": [public_link(row) for row in rows]}, headers=HEADERS)


@router.get('/api/staff/upload-links/{link_id}',
            description='Read a practice-owned card request status and receipt intake without returning the private upload URL.')
async def get_link(link_id: str, request: Request):
    actor = await staff.require_staff(request)
    row = await call(links.owned_request, link_id, actor['practice_id'])
    if not row:
        raise HTTPException(404, 'Upload request not found.', headers=HEADERS)
    return JSONResponse(public_link(row), headers=HEADERS)

class PrebookingRecoveryStatus(BaseModel):
    state: Literal["awaiting_card", "checking", "complete", "card_unavailable",
                   "card_unverified", "review_submission", "visit_date_passed", "expired"]
    result: PrebookingEstimateResponse | None = None

class PrebookingNameAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    given_name: str | None = Field(default=None, min_length=1, max_length=100)
    family_name: str | None = Field(default=None, min_length=1, max_length=100)


@router.get("/api/staff/prebooking/card-recovery/{link_id}", response_model=PrebookingRecoveryStatus,
            description="Read the original staff-requested estimate after the linked insurance card is verified. Polling never sends payer inquiries.")
async def card_recovery_status(link_id: UUID, request: Request):
    actor = await staff.require_staff(request)
    row = await call(links.owned_request, str(link_id), actor["practice_id"])
    if not row or row["created_by"] != actor["id"]:
        raise HTTPException(404, "Estimate continuation not found.", headers=HEADERS)
    if (row.get("prebooking_resume") is None or row["status"] == "revoked"
            and row["prebooking_resume"].get("input_source") != "staff_names"):
        return JSONResponse({"state": "expired", "result": None}, headers=HEADERS)
    return JSONResponse(prebooking_card_resume_store.status(row), headers=HEADERS)


@router.post("/api/staff/prebooking/card-recovery/{link_id}/identity", response_model=PrebookingRecoveryStatus,
             description="Continue the same owner-bound estimate by supplying only its missing patient name fields after electronic identity recovery. No card, DOB re-entry, patient record or new estimate is required. The corrected request resumes the existing agent workflow. Identical retries read the same continuation status.")
async def staff_prebooking_name_answer(link_id: UUID, value: PrebookingNameAnswer, request: Request,
                                       background_tasks: BackgroundTasks):
    actor = await staff.require_staff(request)
    from app.api.routers.staff_flow.staff_prebooking_eligibility import origin_ip_chain
    from app.api.services.prebooking_card_resume import resume_staff_names

    row, created = await call(prebooking_card_resume_store.submit_staff_names, str(link_id), actor,
                              value.model_dump(exclude_none=True), origin_ip_chain(request))
    if created:
        from app.logs.collection_audit import collection_event
        collection_event("prebooking_card_resume", stage="staff_name_answer", outcome="accepted")
        background_tasks.add_task(resume_staff_names, row, True)
    return JSONResponse(prebooking_card_resume_store.status(row), headers=HEADERS)


@router.post("/api/staff/prebooking/card-recovery/retry/{job_id}",
             description="Retry a missing secure patient information link for the original owner-scoped completed estimate. This action makes no payer inquiry.")
async def retry_prebooking_card_link(job_id: UUID, request: Request):
    actor = await staff.require_staff(request)
    from app.api.services.prebooking_card_resume import retry_link
    return JSONResponse(await call(retry_link, str(job_id), actor), headers=HEADERS)


@router.post("/api/staff/upload-links/{link_id}/revoke")
async def revoke(link_id: str, request: Request):
    return JSONResponse(await call(links.revoke, link_id, await staff.require_staff(request)), headers=HEADERS)


@router.get("/api/insurance-upload/{clinic_code}/{upload_code}", response_model=LinkMetadata)
async def get_metadata(clinic_code: LegacyClinicCode, upload_code: UploadCode):
    """Return link state and known fields for its intended clinic patient."""
    # Retain active pre-NPI private links until they expire. Public discovery
    # accepts NPIs only, and every new link stores the clinic NPI.
    row = await call(links.metadata, clinic_code, upload_code)
    return JSONResponse({"clinic_name": row["clinic_name"], "expires_at": row["expires_at"], "status": row["status"],
                         "patient_specific": bool(row["expected_patient_id"]),
                         **({"prebooking": True} if row.get("prebooking_resume") else {}),
                         "fields": await call(links.prefill_for_link, row)}, headers=HEADERS)


@router.post("/api/insurance-upload/{clinic_code}/{upload_code}/read-card", response_model=CardReadResult)
async def read_patient_card(clinic_code: LegacyClinicCode, upload_code: UploadCode, request: Request,
                            files: list[UploadFile] = File(...)):
    """Read card fields absent from the private link's clinic record."""
    staff.check_origin(request)
    row = await call(links.metadata, clinic_code, upload_code)
    await call(links.check_rate, request_address(request), row["practice_id"], "read-card")
    known = await call(links.prefill_for_link, row)
    needed = {key for key in ("given_name", "family_name", "birth_date", "member_id") if not known.get(key)}
    if not needed:
        return JSONResponse({"fields": known}, headers=HEADERS)
    prepared = await prepared_cards(files)
    try:
        fields = await asyncio.to_thread(card_fields, prepared, needed)
    except Exception:
        raise HTTPException(422, "We could not read details from this card. Enter them manually or try a clearer image.", headers=HEADERS) from None
    return JSONResponse({"fields": {**fields, **{key: value for key, value in known.items() if value}}}, headers=HEADERS)


@router.post("/api/insurance-upload/{clinic_code}/{upload_code}")
async def submit(clinic_code: LegacyClinicCode, upload_code: UploadCode, request: Request, background_tasks: BackgroundTasks,
                 files: list[UploadFile] = File(default=[]), given_name: str = Form(default="", max_length=100),
                 family_name: str = Form(default="", max_length=100), birth_date: date | None = Form(default=None),
                 consent: bool = Form(...), member_id: str = Form(default="", max_length=80),
                 submission_id: str | None = Form(default=None, max_length=100),
                 email: str = Form(default="", max_length=254), link_account: bool = Form(default=False),
                 insurer: str = Form(default="", max_length=200),
                 relationship: Literal["self", "dependent"] | None = Form(default=None),
                 subscriber_given_name: str = Form(default="", max_length=100),
                 subscriber_family_name: str = Form(default="", max_length=100),
                 subscriber_birth_date: date | None = Form(default=None)):
    """Save PDF/images and receipt; a patient-specific link uses its requested clinic record.

    Automatic OCR runs after receipt without staff confirmation. Generic links
    require a patient name and birth date for a new unverified intake. Receipt
    does not establish coverage or card authenticity.
    """
    staff.check_origin(request)
    row = await call(links.metadata, clinic_code, upload_code)
    await call(links.check_rate, request_address(request), row["practice_id"], "submit")
    known = await call(links.prefill_for_link, row) if row["expected_patient_id"] else {}
    if not consent:
        raise HTTPException(422, "Confirm that you agree to send this information to the clinic.", headers=HEADERS)
    if not row["expected_patient_id"] and (not given_name.strip() or not family_name.strip() or not birth_date):
        raise HTTPException(422, "Enter the patient's name and a valid date of birth.", headers=HEADERS)
    if row["expected_patient_id"] and not member_id.strip():
        member_id = known.get("member_id", "")
    if birth_date and not date(1850, 1, 1) <= birth_date <= date.today():
        raise HTTPException(422, "Enter the patient's name and a valid date of birth.", headers=HEADERS)
    prepared = [] if row.get("prebooking_resume") and not files else await prepared_cards(files)
    fields = {} if row["expected_patient_id"] else {"given_name": given_name.strip(), "family_name": family_name.strip(), "birth_date": birth_date.isoformat()}
    if member_id.strip():
        fields["member_id"] = member_id.strip()
    if row.get("prebooking_resume") and insurer.strip():
        fields["insurer"] = insurer.strip()
    if row.get("prebooking_resume") and relationship:
        fields["relationship"] = relationship
        if relationship == "dependent":
            if not subscriber_given_name.strip() or not subscriber_family_name.strip():
                raise HTTPException(422, "Enter the name printed on the policyholder's card.", headers=HEADERS)
            fields.update(subscriber_given_name=subscriber_given_name.strip(), subscriber_family_name=subscriber_family_name.strip())
            if subscriber_birth_date:
                if not date(1850, 1, 1) <= subscriber_birth_date <= date.today():
                    raise HTTPException(422, "Enter a valid policyholder birth date.", headers=HEADERS)
                fields["subscriber_birth_date"] = subscriber_birth_date.isoformat()
    if email.strip():
        try:
            fields["email"] = clinic_email._address(email)
        except ValueError as exc:
            raise HTTPException(422, str(exc), headers=HEADERS) from None
    from app.api.routers.patient_clinic_account import portal_patient_for_upload
    portal_patient_id = await portal_patient_for_upload(request, fields, link_account) if not row["expected_patient_id"] else None
    resume_options = {}
    if row.get("prebooking_resume"):
        from app.api.routers.staff_flow.staff_prebooking import origin_ip_chain
        resume_options["prebooking_ip_chain"] = origin_ip_chain(request)
    try:
        result, is_new = await call(links.submit, clinic_code, upload_code, fields, prepared, submission_id,
                                    portal_patient_id, bool(known.get("member_id") and member_id.strip() == known["member_id"]),
                                    **resume_options)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "The card could not be saved. Please try again with the same files.", headers=HEADERS) from None
    if row.get("prebooking_resume") and not os.getenv("ECS_CONTAINER_METADATA_URI_V4"):
        from app.api.services.prebooking_card_resume import resume_local_upload
        background_tasks.add_task(resume_local_upload, row["id"])
    if is_new and row["expected_patient_id"] and not (all(known.get(key) for key in ("given_name", "family_name", "birth_date")) and member_id.strip()):
        background_tasks.add_task(read_submitted_card, row["id"], row["practice_id"], prepared)
    return JSONResponse(result, status_code=201 if is_new else 200, headers=HEADERS)


@router.post("/api/staff/intakes/{intake_id}/read-card")
async def read_card(intake_id: str, request: Request):
    """Reread saved card images with alternate OCR layout when the primary read misses identity details."""
    actor = await staff.require_staff(request)
    record = await staff.owned_intake(intake_id, actor)
    if record.get("patient") or record.get("workflows"):
        raise HTTPException(409, "Card reading is available before the patient is confirmed.", headers=HEADERS)
    if not record["documents"]:
        raise HTTPException(422, "This intake has no saved card files to read.", headers=HEADERS)
    await call(links.check_rate, actor["id"], actor["practice_id"], "staff-read-card")
    try:
        contents = []
        for document in record["documents"]:
            contents.append(await run_in_threadpool(object_store.get_object_bytes, document["object_key"]))
        fields, evidence, counts = await asyncio.wait_for(
            asyncio.to_thread(v1_sources.read_card_fields, contents), timeout=20)
        evidence_sources, offset = {}, 0
        for document, count in zip(record["documents"], counts):
            evidence_sources.update({number + offset: {"document_id": document["id"], "source_filename": document["filename"], "source_page": number} for number in range(1, count + 1)})
            offset += count
        for item in evidence.values():
            item.update(evidence_sources.get(item.get("page"), {}))
        if fields.get("member_name"):
            fields["subscriber_name"] = fields["member_name"]
    except Exception:
        raise HTTPException(422, "The saved card could not be read automatically. The original is still saved; review it and enter the details.", headers=HEADERS) from None
    result = await call(links.save_card_reading, intake_id, actor, fields, evidence, record["updated_at"])
    return JSONResponse(staff.public(result), headers=HEADERS)
