"""Patient-owned entry point for ClinicForce's pre-booking decision."""

from __future__ import annotations

from datetime import date
from uuid import UUID

import json
from typing import Literal

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError, model_validator

from app.api.routers.patient_clinic_account import _profile
from app.api.routers.patient_uploads import prepared_cards
from app.api.routers.staff import NO_STORE, check_origin
from app.api.routers.staff_flow import prebooking_progress
from app.api.routers.staff_flow.staff_prebooking import estimate_prebooking, origin_ip_chain
from app.api.schemas.prebooking import PrebookingEstimateRequest, PrebookingPlanRequest
from app.core import clinic_store, prebooking_recovery_store, staff_store
from app.insurance import identity, prebooking, v1_sources
from app.insurance.patient_card_extraction import _pages
from app.insurance.prebooking_bootstrap import plan

router = APIRouter(tags=["Patient pre-booking"])


class PatientPrebookingRequest(PrebookingPlanRequest):
    clinic_npi: str = Field(pattern=r"^[0-9]{10}$")
    insurer: str = Field(default="", max_length=200)
    service_date: date | None = Field(default=None, description="Optional intended visit date; defaults to the clinic current date.")
    member_id: str = Field(default="", max_length=80)
    planning_resume_job_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
    relationship: Literal["self", "dependent"] = "self"
    subscriber_given_name: str = Field(default="", max_length=100)
    subscriber_family_name: str = Field(default="", max_length=100)
    subscriber_birth_date: date | None = None

    @model_validator(mode="after")
    def validate_policyholder(self):
        if self.relationship == "dependent" and not (self.subscriber_given_name.strip() and self.subscriber_family_name.strip()):
            raise ValueError("Enter the policyholder's first and last names for dependent coverage.")
        if self.relationship == "self" and (self.subscriber_given_name or self.subscriber_family_name or self.subscriber_birth_date):
            raise ValueError("Provide separate policyholder details only for dependent coverage.")
        return self


class PatientPrebookingContact(BaseModel):
    name: str | None = None
    phone: str | None = None
    questions: list[str] = Field(default_factory=list)


class PatientPrebookingResult(BaseModel):
    clinic: str
    amount_cents: int | None = Field(ge=0, description="Nonnegative upfront collection amount in cents, or null during unfinished or failed technical recovery.")
    basis: str = Field(description="Calculation or clinic collection policy supporting the upfront amount.")
    recovery_job_id: str | None = None
    recovery_pending: bool = False
    estimated_patient_responsibility_cents: int | None = Field(default=None, ge=0,
        description="Complete supported patient estimate. Null when responsibility is undetermined.")
    conditional_patient_share_cents: int | None = Field(default=None, ge=0, description="Modeled patient share using an approved reference with unresolved actual allowance; distinct from complete responsibility and upfront collection.")
    conditional_patient_share_range_cents: tuple[int, int] | None = Field(default=None, description="Modeled lower and upper patient share while deductible or allowance evidence is unresolved. Not a complete financial decision.")
    eligibility_verification: Literal["verified_active", "verified_inactive", "rejected", "unverified"] = "unverified"
    decision: Literal["insured", "partial", "deposit", "self_pay", "protected", "deferred", "hold", "pending", "unavailable"]
    message: str
    question: str | None = None
    question_kind: Literal["visit", "card"] | None = None
    planning_resume_job_id: str | None = None
    card_question: str | None = None
    payer_contact: PatientPrebookingContact | None = None


def _linked_card(practice_id: str, profile) -> dict:
    """Read one unique card the patient explicitly linked to their own account."""
    with staff_store._connection() as connection:
        rows = connection.execute("""SELECT fields FROM staff_intakes
            WHERE practice_id = %s AND source_portal_patient_id = %s AND source = 'patient_upload'
            AND fields->>'birth_date' = %s AND lower(fields->>'given_name') = lower(%s)
            AND lower(fields->>'family_name') = lower(%s)
            ORDER BY updated_at DESC LIMIT 20""",
            (practice_id, profile.patient_id, profile.birth_date, profile.given_name, profile.family_name)).fetchall()
    policies = {(str(row["fields"].get("payer") or "").strip(), str(row["fields"].get("member_id") or "").strip())
                for row in rows}
    usable = {(payer, member) for payer, member in policies if payer and member}
    if len(usable) != 1:
        return {}
    payer, member = usable.pop()
    return {"insurer": payer, "member_id": member}


@router.post("/api/patient/prebooking/read-card",
             description="Read the insurer and member ID from a card uploaded by the signed-in patient. The estimate separately binds coverage to the patient. Card images stay in this request.")
async def read_card(request: Request, files: list[UploadFile] = File(...)):
    check_origin(request)
    profile = await _profile(request)
    if not profile or not profile.given_name or not profile.family_name:
        raise HTTPException(401, "Sign in with a patient profile before reading an insurance card.")
    if not await run_in_threadpool(clinic_store.allow_action, "patient-prebooking-card", profile.patient_id, 6, 3600):
        raise HTTPException(429, "You’ve reached the hourly limit for card reads.")
    prepared = await prepared_cards(files)
    try:
        pages = await run_in_threadpool(_pages, [content for _, content, _ in prepared])
        fields, _ = v1_sources.card_fields(pages)
    except (ValueError, RuntimeError):
        raise HTTPException(422, "ClinicForce could not read the card. Try a clearer image or enter the card details.") from None
    if not (fields.get("member_id") or fields.get("payer")):
        raise HTTPException(422, "ClinicForce could not read the insurer or member ID. Try a clearer image.")
    return JSONResponse({"member_id": fields.get("member_id") or "", "insurer": fields.get("payer") or ""},
                        headers=NO_STORE)


@router.post("/api/patient/prebooking/check", response_model=PatientPrebookingResult,
             responses={200: {"content": {prebooking_progress.MEDIA_TYPE: {"schema": {"type": "string"}}}}},
             description="Return the signed-in patient’s pre-booking collection decision. ClinicForce uses the "
             "patient profile, any linked coverage or supplied insurance identifiers, and current benefits. "
             "The response separates estimated patient responsibility, upfront collection and eligibility. An unanswered planning question can preserve independent eligibility, hold collection, and return a scoped continuation token for a corrected answer. It includes an applicable payer contact and unresolved questions when electronic recovery is exhausted. "
             "Send Accept: application/x-ndjson to receive phase events before the terminal decision.")
async def patient_prebooking(value: PatientPrebookingRequest, request: Request):
    check_origin(request)
    profile = await _profile(request)
    if not profile or not all((profile.given_name, profile.family_name, profile.birth_date)):
        raise HTTPException(401, "Pre-booking needs a signed-in ClinicForce account with a complete patient profile.")
    clinic = await run_in_threadpool(clinic_store.get_public_clinic, value.clinic_npi)
    if not clinic:
        raise HTTPException(404, "ClinicForce could not find a clinic with this NPI.")
    if not await run_in_threadpool(clinic_store.allow_action, "patient-prebooking",
                                  f"{profile.patient_id}:{clinic['id']}", 10, 3600):
        raise HTTPException(429, "You’ve reached the hourly limit for pre-booking checks.")

    chain = origin_ip_chain(request)
    return await prebooking_progress.response(request, lambda: _check(value, profile, clinic, chain))


@router.get("/api/patient/prebooking/recovery/{job_id}",
            description="Read the signed-in patient's own estimate after background recovery.")
async def get_patient_recovery(job_id: UUID, request: Request):
    profile = await _profile(request)
    if not profile:
        raise HTTPException(401, "Sign in to see your estimate.")
    record = await run_in_threadpool(prebooking_recovery_store.read, str(job_id), profile.patient_id, True)
    if not record:
        raise HTTPException(404, "Pre-booking recovery not found.")
    result = record["result"]
    return JSONResponse({"state": record["state"], "phase": record.get("phase"), "result": _patient_view(result, result.get("clinic_name", "Clinic"))
                         if result else None}, headers=NO_STORE)


async def _check(value: PatientPrebookingRequest, profile, clinic: dict, chain: str | None) -> JSONResponse:
    prebooking_progress.publish("searching_records")
    elects_cash = prebooking.cash_election(value.insurer, value.member_id)
    if not elects_cash and not (value.member_id.strip() and value.insurer.strip()):
        linked = await run_in_threadpool(_linked_card, clinic["id"], profile)
        if (linked and (not value.member_id or identity.normalized(value.member_id) ==
                        identity.normalized(linked["member_id"]))
                and (not value.insurer or identity.normalized(value.insurer) ==
                     identity.normalized(linked["insurer"]))):
            value = value.model_copy(update=linked)
    planned = await run_in_threadpool(plan, value.reason, value.visit_type, clinic["id"])
    services = [{"code": row["code"], "units": row["default_units"]}
                for group in planned["groups"] for row in group["codes"] if row["selected_by_default"]]
    try:
        scenario = PrebookingEstimateRequest.model_validate({
            **value.model_dump(exclude={"clinic_npi", "insurer"}),
            "insurer_text": value.insurer, "given_name": profile.given_name,
            "family_name": profile.family_name, "birth_date": profile.birth_date,
            "selected_services": services, "planning_source": planned["planning"]["source"],
        })
    except ValidationError:
        raise HTTPException(422, "Enter valid insurance card details.") from None
    response = await estimate_prebooking(scenario, {"practice_id": clinic["id"], "practice_name": clinic["name"],
                                                    "id": profile.patient_id, "patient_self_service": True,
                                                    "origin_ip_chain": chain})
    return JSONResponse(_patient_view(json.loads(response.body), clinic["name"]), headers=NO_STORE)


def _patient_view(result: dict, clinic_name: str) -> dict:
    collection = result["collection"]
    if result.get("recovery_pending") or collection.get("decision") in {"pending", "unavailable"}:
        return {"clinic": clinic_name, "amount_cents": None, "decision": "pending" if result.get("recovery_pending") else "unavailable",
                "basis": "recovery_in_progress" if result.get("recovery_pending") else collection.get("basis", "recovery_unavailable"),
                "recovery_job_id": result.get("recovery_job_id"), "recovery_pending": result.get("recovery_pending", False),
                "message": "ClinicForce is continuing this estimate in the background." if result.get("recovery_pending") else collection.get("reason")}
    messages = {
        "insured": "ClinicForce calculated your upfront amount from the applicable insurance benefits.",
        "partial": "ClinicForce found an amount for one part of your visit. Other services may have a separate balance.",
        "deposit": "ClinicForce calculated a refundable deposit for the planned visit.",
        "self_pay": "ClinicForce priced the planned visit using the clinic’s active self-pay schedule.",
        "protected": ("The payer reports Medicaid protection for your medical cost sharing."
                      if result.get("cost_share_protected") else
                      "The payer reports QMB protection for Medicare cost sharing on covered services."),
        "deferred": collection.get("reason") or "Collect $0 upfront. Reconcile after claim processing.",
        "hold": collection.get("reason") or "Hold collection at $0; patient responsibility is unknown.",
    }
    call = result.get("payer_call")
    contact = {key: call.get(key) for key in ("name", "phone", "questions")} if call else None
    conditional = (result.get("patient_max_cents") if result.get("estimate_status") == "conditional"
                   and collection.get("decision") == "deferred" and "clinic_rate" in (result.get("financial_gaps") or [])
                   and result.get("patient_min_cents") == result.get("patient_max_cents")
                   and collection.get("estimated_patient_responsibility_cents") is None else None)
    modeled = (result.get("patient_min_cents"), result.get("patient_max_cents"))
    conditional_range = modeled if (result.get("estimate_status") == "conditional"
        and all(type(value) is int for value in modeled) and modeled[0] < modeled[1]
        and collection.get("estimated_patient_responsibility_cents") is None) else None
    return {"clinic": clinic_name, "amount_cents": collection.get("amount_cents") or 0,
                         "recovery_job_id": result.get("recovery_job_id"),
                         "recovery_pending": result.get("recovery_pending", False),
                         "payer_contact": contact,
                         "estimated_patient_responsibility_cents": collection.get("estimated_patient_responsibility_cents"),
                         "conditional_patient_share_cents": conditional,
                         "conditional_patient_share_range_cents": conditional_range,
                         "eligibility_verification": result.get("eligibility_verification", "unverified"),
                         "decision": collection["decision"], "basis": collection.get("basis") or collection["decision"], "message": messages[collection["decision"]],
                         "question": result.get("planning_question") or result.get("patient_question"),
                         "question_kind": ("visit" if result.get("planning_question") or result.get("planning_provisional") or
                                            result.get("recovery_reason") == "visit_setting" else "card")
                         if result.get("planning_question") or result.get("patient_question") else None,
                         "planning_resume_job_id": result.get("planning_resume_job_id"),
                         "card_question": result.get("patient_question") if result.get("planning_question") and result.get("patient_question") != result.get("planning_question") else None}
