"""Record confirmed payer financial terms for one exact staff estimate."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from psycopg import Error as DatabaseError

from app.api.routers import staff
from app.api.schemas.prebooking import PrebookingEstimateResponse
from app.core import prebooking_recovery_store
from app.insurance import prebooking_benefit_review, prebooking_collection, prebooking_verified_answers
from app.logs.collection_audit import collection_event


class PayerAnswers(BaseModel, extra="forbid"):
    verification_token: str = Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    reference: str = Field(min_length=1, max_length=120, description="Payer call reference number. Do not enter member identifiers.")
    deductible_remaining_cents: int | None = Field(default=None, ge=0, le=100_000_000, strict=True)
    oop_remaining_cents: int | None = Field(default=None, ge=0, le=100_000_000, strict=True)
    deductible_applies: bool | None = Field(default=None, strict=True)
    copay_cents: int | None = Field(default=None, ge=0, le=100_000_000, strict=True)
    coinsurance_basis_points: int | None = Field(default=None, ge=0, le=10_000, strict=True, description="Percentage in hundredths, e.g. 2000 represents 20%.")
    cost_share_sequence: Literal["deductible_first", "copay_first"] | None = None

    @field_validator("reference")
    @classmethod
    def clean_reference(cls, value: str) -> str:
        if not value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("Enter the call reference without control characters")
        return value.strip()


def _recalculate(result: dict, scope: dict, answers: dict, practice_id: str) -> dict:
    required = set(scope.get("fields") or [])
    supplied = set(answers) - ({"cost_share_sequence"} if scope.get("sequence_allowed") else set())
    if supplied != required:
        raise HTTPException(422, "Enter each applicable financial term requested for this visit.")
    if (result.get("collection_blocker") or result.get("qmb_protected") or result.get("cost_share_protected")
            or result.get("medicare_scheduling") or result.get("network_status") != "in_network"
            or (result.get("coverage") or {}).get("status") != "active_today"
            or prebooking_collection.configured_policy(practice_id, scope["payer_id"]).get("mode") != "collect_supported_advance"):
        raise HTTPException(409, "Collection is on hold under the applicable coverage or clinic policy. Recheck the estimate.")
    rows = prebooking_verified_answers.calculate(scope, answers)
    if not rows or len(rows) != len(result.get("lines") or []):
        raise HTTPException(409, "The recorded terms do not complete the scoped calculator inputs. Verify the order of positive copay and coinsurance or recheck the estimate.")
    share = sum(row["patient_cents"] for row in rows)
    allowed = sum(row["allowed_cents"] for row in rows)
    if not 0 <= share <= allowed <= 100_000_000:
        raise HTTPException(409, "The updated amounts do not reconcile with the applicable fees.")
    basis = "payer_verified_terms" if set(answers) - {"deductible_remaining_cents", "oop_remaining_cents"} else "payer_verified_balances"
    collection = {"amount_cents": max(0, share - scope["paid_cents"]), "decision": "insured", "components": None,
                  "basis": basis if share else "verified_zero_share",
                  "estimated_patient_responsibility_cents": share,
                  "reason": ("The clinic recalculated the visit estimate from the payer-confirmed financial terms and applicable fees. "
                             "Verified prior payments have been deducted. Reconcile the final amount after claim processing."
                             if share else "The payer-confirmed financial terms and applicable benefits establish a zero patient share for the planned services.")}
    display = {key: value for key, value in prebooking_verified_answers.display_answers(answers).items()
               if key not in {"deductible_applies", "cost_share_sequence"}}
    updated = {**result, "collection": collection, "patient_min_cents": share, "patient_max_cents": share,
            "allowed_total_cents": allowed, "plan_total_cents": allowed - share, "estimate_status": "priced",
            "lines": [{**line, "allowed_cents": row["allowed_cents"], "patient_cents": row["patient_cents"],
                       "issues": [issue for issue in line.get("issues") or [] if not prebooking_verified_answers.resolved_balance_issue(issue)],
                       "benefits": {**(line.get("benefits") or {}), **display}}
                      for line, row in zip(result.get("lines") or [], rows, strict=True)],
            "benefits": {**(result.get("benefits") or {}), **display}, "financial_gaps": [],
            "payer_answer_verification": None, "payer_call": None, "next_steps": [], "deposit_lines": [],
            "provider_verified_financial_answers": True}
    updated["issues"] = [issue for issue in result.get("issues") or []
                         if not prebooking_verified_answers.resolved_balance_issue(issue)]
    if result.get("benefit_review") is not None:
        updated["benefit_review"] = {**result["benefit_review"], **prebooking_benefit_review.completeness(updated)}
    return updated


@staff.router.post("/prebooking-estimate/payer-answers", response_model=PrebookingEstimateResponse,
    description="Record the exact visit's missing applicable financial terms from a referenced payer call. The completed "
    "estimate must belong to the current staff member and clinic. ClinicForce validates the scope and collection "
    "policy, recalculates from the stored benefits and fees, and returns the updated arrival decision without a payer submission.")
async def prebooking_payer_answers(value: PayerAnswers, request: Request):
    actor = await staff.require_staff(request)
    answers = value.model_dump(exclude={"verification_token", "reference"}, exclude_none=True)
    receipt = {"reference": value.reference, "answers": answers,
               "recorded_at": datetime.now(timezone.utc).isoformat()}
    try:
        result = await run_in_threadpool(prebooking_recovery_store.record_payer_answers, value.verification_token,
            actor["id"], actor["practice_id"], receipt, lambda result, scope: _recalculate(result, scope, answers, actor["practice_id"]))
    except (DatabaseError, RuntimeError):
        raise HTTPException(503, "ClinicForce could not save the payer answers. Try again.") from None
    if result is None:
        raise HTTPException(404, "This estimate is no longer available for payer-answer verification. Check again.")
    collection_event("prebooking_payer_answers_recorded", stage="prebooking", practice_id=actor["practice_id"],
                     staff_id=actor["id"], count=len(answers), outcome="recalculated")
    return JSONResponse(result, headers=staff.NO_STORE)
