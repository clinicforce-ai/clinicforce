"""Patient-owned entry point for ClinicForce's pre-booking decision."""

from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from app.api.routers.patient_clinic_account import _profile
from app.api.routers.patient_uploads import prepared_cards
from app.api.routers.staff import NO_STORE, check_origin
from app.api.routers.staff_flow.staff_prebooking import estimate_prebooking
from app.api.schemas.prebooking import PrebookingEstimateRequest, PrebookingPlanRequest
from app.core import clinic_store, staff_store
from app.insurance import identity, prebooking_good_faith, v1_sources
from app.insurance.patient_card_extraction import _pages
from app.insurance.prebooking_bootstrap import plan

router = APIRouter(tags=["Patient pre-booking"])


class PatientPrebookingRequest(PrebookingPlanRequest):
    clinic_npi: str = Field(pattern=r"^[0-9]{10}$")
    service_date: str
    insurer: str = Field(default="", max_length=200)
    member_id: str = Field(default="", max_length=80)
    relationship: Literal["self", "dependent"] = "self"
    subscriber_given_name: str = Field(default="", max_length=100)
    subscriber_family_name: str = Field(default="", max_length=100)
    subscriber_birth_date: str | None = None
    payment_preference: Literal["insurance", "self_pay"] = "insurance"
    public_coverage: Literal["yes", "no", "unsure"] = "unsure"


class PatientPrebookingResult(BaseModel):
    clinic: str
    amount_cents: int = Field(ge=0)
    decision: Literal["insured", "partial", "deposit", "self_pay", "deferred"]
    message: str
    question: str | None = None
    question_kind: Literal["visit", "card", "payment"] | None = None
    self_pay_items: list[dict] = Field(default_factory=list)
    good_faith_estimate: dict[str, str] | None = None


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
             description="Read the signed-in patient's insurance card for pre-booking. Card images stay in this request.")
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
    printed = identity.normalized(fields.get("member_name"))
    names = {identity.normalized(f"{profile.given_name} {profile.family_name}"),
             identity.normalized(f"{profile.family_name} {profile.given_name}")}
    if printed not in names or fields.get("birth_date") and (
            identity.birth_date(fields["birth_date"]) != profile.birth_date):
        raise HTTPException(422, "ClinicForce could not match the printed card name to your patient profile.")
    return JSONResponse({"member_id": fields.get("member_id") or "", "insurer": fields.get("payer") or ""},
                        headers=NO_STORE)


@router.post("/api/patient/prebooking/check", response_model=PatientPrebookingResult,
             description="Return the signed-in patient’s pre-booking collection decision. The patient supplies "
             "their own card policy or elects self-pay. ClinicForce chooses services and makes the decision. "
             "Only the amount, action and a targeted question are returned to the patient.")
async def patient_prebooking(value: PatientPrebookingRequest, request: Request):
    check_origin(request)
    profile = await _profile(request)
    if not profile or not all((profile.given_name, profile.family_name, profile.birth_date)):
        raise HTTPException(401, "Sign in to ClinicForce and enter your name and birth date in your patient profile.")
    clinic = await run_in_threadpool(clinic_store.get_public_clinic, value.clinic_npi)
    if not clinic:
        raise HTTPException(404, "ClinicForce could not find a clinic with this NPI.")
    if not await run_in_threadpool(clinic_store.allow_action, "patient-prebooking",
                                  f"{profile.patient_id}:{clinic['id']}", 10, 3600):
        raise HTTPException(429, "You’ve reached the hourly limit for pre-booking checks.")

    def deferred(question: str, kind: str) -> JSONResponse:
        return JSONResponse({"clinic": clinic["name"], "amount_cents": 0, "decision": "deferred",
                             "message": "ClinicForce’s current decision is $0 upfront.",
                             "question": question, "question_kind": kind}, headers=NO_STORE)

    if value.payment_preference == "self_pay" and value.public_coverage != "no":
        return deferred("Do you have Medicare, Medicaid, CHIP or other government health coverage? "
                        "Use your insurance card here if you have coverage or are unsure.", "payment")
    if value.payment_preference == "insurance":
        if not value.member_id.strip() or not value.insurer.strip():
            linked = await run_in_threadpool(_linked_card, clinic["id"], profile)
            if (linked and (not value.member_id or identity.normalized(value.member_id) ==
                            identity.normalized(linked["member_id"]))
                    and (not value.insurer or identity.normalized(value.insurer) ==
                         identity.normalized(linked["insurer"]))):
                value = value.model_copy(update=linked)
        if not value.member_id.strip() or not value.insurer.strip():
            return deferred("What insurance company and member ID are printed on your current card?", "card")
        if value.relationship == "dependent" and not (
                value.subscriber_given_name.strip() and value.subscriber_family_name.strip()):
            return deferred("What is the policyholder’s first and last name as printed on the card?", "card")
    planned = await run_in_threadpool(plan, value.reason, value.visit_type, clinic["id"])
    services = [{"code": row["code"], "units": row["default_units"]}
                for group in planned["groups"] for row in group["codes"] if row["selected_by_default"]]
    if not services:
        return deferred(planned["planning"].get("question") or "What kind of visit or test are you planning?", "visit")
    try:
        scenario = PrebookingEstimateRequest.model_validate({
            **value.model_dump(exclude={"clinic_npi", "insurer", "public_coverage"}),
            "insurer_text": value.insurer, "given_name": profile.given_name,
            "family_name": profile.family_name, "birth_date": profile.birth_date,
            "selected_services": services, "planning_source": planned["planning"]["source"],
        })
    except ValidationError:
        raise HTTPException(422, "Enter a valid visit date and insurance card details.") from None
    response = await estimate_prebooking(scenario, {"practice_id": clinic["id"], "practice_name": clinic["name"],
                                                    "id": profile.patient_id, "patient_self_service": True})
    result = json.loads(response.body)
    collection = result["collection"]
    messages = {
        "insured": "ClinicForce calculated your upfront amount from the applicable insurance benefits.",
        "partial": "ClinicForce found an amount for one part of your visit. Other services may have a separate balance.",
        "deposit": "ClinicForce calculated a refundable deposit for the planned visit.",
        "self_pay": "ClinicForce priced the planned visit using the clinic’s active self-pay schedule.",
        "deferred": "ClinicForce’s current decision is $0 upfront. Insurance may apply a balance after processing the visit.",
    }
    labels = {row["code"]: row.get("label") for group in planned["groups"] for row in group["codes"]}
    items = [{**item, "label": labels.get(item["code"])} for item in result.get("self_pay_items", [])]
    good_faith = (await prebooking_good_faith.estimate(clinic, profile, value.service_date, value.reason,
                                                     items, collection["amount_cents"])
                  if collection["decision"] == "self_pay" else None)
    return JSONResponse({"clinic": clinic["name"], "amount_cents": collection["amount_cents"],
                         "decision": collection["decision"], "message": messages[collection["decision"]],
                         "question": result.get("patient_question"),
                         "question_kind": ("visit" if result.get("planning_provisional") or
                                            result.get("recovery_reason") == "visit_setting" else "card")
                         if result.get("patient_question") else None,
                         "self_pay_items": items, "good_faith_estimate": good_faith}, headers=NO_STORE)
