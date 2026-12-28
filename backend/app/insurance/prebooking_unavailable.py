"""Unsaved numeric clinic collection policy when a payer check is unavailable."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from app.insurance import prebooking_benefit_review, prebooking_booking, prebooking_cash, prebooking_medicare, prebooking_requirements, stedi_payers

RECEIPT_CONFLICT = "Conflicting retained Stedi replies for this exact inquiry require Stedi reconciliation before another submission."


def planning_hold(answer: dict, question: str) -> dict:
    """Keep independently established eligibility while the care scope is unknown."""
    prebooking_medicare.apply_scheduling(answer)
    answer.update(planning_question=question, planning_provisional=True, estimate_status="needs_review",
                  eligibility_verification={"active_today": "verified_active", "inactive_today": "verified_inactive",
                                            "payer_rejected": "rejected"}.get(answer["coverage"]["status"], "unverified"))
    answer["collection"] = {"amount_cents": 0, "decision": "hold", "basis": "provisional_service_plan",
                            "components": None, "estimated_patient_responsibility_cents": None,
                            "reason": "Hold collection at $0 until the planned services are confirmed. Patient responsibility is unknown. " + question}
    answer["booking_readiness"] = prebooking_booking.assess(answer, {}, answer.get("payment_preference") or "insurance", [], {}, answer["checked_on"])
    return answer


def result(practice_id: str, details: dict, payer: dict, service_date: str,
           selected: list[dict], reason: str | None = None,
           eligibility_support: str | None = "NOT_SUPPORTED",
           planning_provisional: bool = False, recovery_reason: str | None = None) -> dict:
    message = reason or ("Stedi does not support real-time eligibility for this insurer. "
                         "Coverage, this member's benefits and the insured arrival amount are unverified.")
    issues = [message]
    missing = prebooking_requirements.missing(details, payer)
    required_identity_fields = []
    if (stedi_payers.original_medicare_route(payer) and missing and set(missing) <= {"given_name", "family_name"}
            and recovery_reason in {"identity_not_found", "identity_source_unavailable", "patient_identity"}):
        required_identity_fields = list(missing)
        name = "first and last name" if len(missing) == 2 else "first name" if "given_name" in missing else "last name"
        details = {**details, "patient_question": f"Enter the beneficiary’s {name} as printed on the Medicare card in the secure patient information link. A card upload is optional."}
    elif not stedi_payers.original_medicare_route(payer) and details.get("offer_patient_card"):
        required_identity_fields = prebooking_benefit_review.missing_identity_names(details, recovery_reason)
        if required_identity_fields:
            details = {**details, "patient_question": "Enter the missing patient name to continue insurance discovery. A card upload is optional."}
    collection = {"amount_cents": None, "basis": "needs_review", "components": None,
                  "reason": "No insurer-verified patient share was calculated. " + message}
    answer = {"coverage": {"status": "needs_review", "message": message,
                           "coverage_start": None, "coverage_end": None},
              "payer": payer["displayName"], "checked_at": datetime.now(timezone.utc).isoformat(),
              "checked_on": service_date, "check_ids": [],
              "patient_given_name": details["given_name"],
              "patient_family_name": details["family_name"],
              "patient_birth_date": details["birth_date"], "patient_address": None,
              "network_status": "unknown", "network_evidence": None,
              "plan_name": None, "plan_type": None, "benefits": None, "lines": [],
              "allowed_total_cents": None, "plan_total_cents": None,
              "patient_min_cents": None, "patient_max_cents": None,
              "estimate_status": "needs_review", "collection": collection,
              "planning_provisional": planning_provisional,
              "payment_preference": details.get("payment_preference"),
              "collection_blocker": details.get("collection_blocker"),
              "recovery_reason": recovery_reason,
              "identity_dependencies": details.get("identity_dependencies") or [],
              "required_patient_identity_fields": required_identity_fields,
              "offer_patient_card": details.get("offer_patient_card", False),
              "deposit_protected": details.get("deposit_protected", False),
              "patient_question": details.get("patient_question") or ("Which insurer and member ID are printed on your current insurance card?"
                                   if not details.get("member_id") and details.get("payment_preference") != "self_pay"
                                   else None),
              "cash_reference": None, "issues": issues,
              "stedi_eligibility_support": eligibility_support}
    if question := details.get("planning_question"):
        return planning_hold(answer, question)
    if recovery_reason == "retained_receipt_conflict":
        answer["eligibility_verification"] = "unverified"
        answer["collection"] = {"amount_cents": 0, "decision": "hold", "basis": "eligibility_unresolved",
                                "components": None, "estimated_patient_responsibility_cents": None,
                                "reason": "Hold collection at $0. Patient responsibility is unknown. " + message}
        answer["booking_readiness"] = prebooking_booking.assess(answer, {}, "insurance", selected, {}, service_date)
        return answer
    if details.get("payment_preference") == "self_pay":
        answer["_four_area_self_pay"] = bool(re.fullmatch(r"EMG\s*4\s*Areas", details.get("reason", "").strip(), re.I))
    return prebooking_cash.finalize(answer, practice_id, payer, service_date, selected)
