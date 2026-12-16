"""Unsaved numeric clinic collection policy when a payer check is unavailable."""

from __future__ import annotations

from datetime import datetime, timezone

from app.insurance import prebooking_cash


def result(practice_id: str, details: dict, payer: dict, service_date: str,
           selected: list[dict], reason: str | None = None,
           eligibility_support: str | None = "NOT_SUPPORTED",
           planning_provisional: bool = False) -> dict:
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
              "cash_reference": None, "issues": issues,
              "stedi_eligibility_support": eligibility_support}
    return prebooking_cash.finalize(answer, practice_id, payer, service_date, selected)
