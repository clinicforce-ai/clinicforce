"""Unsaved numeric clinic collection policy when a payer check is unavailable."""

from __future__ import annotations

from datetime import datetime, timezone

from app.insurance import prebooking_cash


def result(practice_id: str, details: dict, payer: dict, service_date: str,
           selected: list[dict], reason: str | None = None,
           eligibility_support: str | None = "NOT_SUPPORTED",
           planning_provisional: bool = False, recovery_reason: str | None = None,
           alternate: dict | None = None) -> dict:
    message = reason or ("Stedi does not support real-time eligibility for this insurer. "
                         "Coverage, this member's benefits and the insured arrival amount are unverified.")
    issues = [message]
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
              "offer_patient_card": details.get("offer_patient_card", False),
              "deposit_protected": details.get("deposit_protected", False),
              "patient_question": details.get("patient_question") or ("Which insurer and member ID are printed on your current insurance card?"
                                   if not details.get("member_id") and details.get("payment_preference") != "self_pay"
                                   else None),
              "cash_reference": None, "issues": issues,
              "stedi_eligibility_support": eligibility_support}
    if alternate and type(alternate.get("active")) is bool:
        answer["coverage"].update(status="active_today" if alternate["active"] else "inactive_today",
                                  message="Availity returned coverage for this patient, payer and visit date. "
                                          "The selected service amounts remain unresolved.")
        if any(any(label in str(plan.get("insuranceType") or "").casefold() for label in
                   ("medicare", "medicaid", "chip")) for plan in alternate.get("plans") or []):
            answer["deposit_protected"] = True
    return prebooking_cash.finalize(answer, practice_id, payer, service_date, selected)
