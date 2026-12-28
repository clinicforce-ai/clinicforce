"""Apply NMCT's existing Aetna office-copay policy to a bound date echo."""
from __future__ import annotations

import re
from datetime import date

from app.insurance import aetna_fees, payer_fees, commercial, identity, network_participation
from psycopg import Error as DatabaseError


_OFFICE_CODES = {str(code) for code in (*range(99202, 99206), *range(99212, 99216))}
_REQUEST_DATE = "_prebooking_aetna_office_request_date"


def office_scope(practice_id: str, lines: list[dict], context: dict | None) -> bool:
    return (network_participation.is_nmct_practice(practice_id)
            and (context or {}).get("place_of_service") == "11"
            and len(lines) == 1 and lines[0].get("code") in _OFFICE_CODES
            and lines[0].get("units") == 1 and not lines[0].get("modifiers"))


def needs_retained_request(practice_id: str, payer_name: str, lines: list[dict], pos: str | None,
                           payload: dict, day: str) -> bool:
    return (office_scope(practice_id, lines, {"place_of_service": pos})
            and aetna_fees.is_aetna_payer(payer_name or "")
            and commercial.normalize_stedi_271(payload, "30", False, service_date=day).get("service_date_matches") is False)


def bind_request(payload: dict, details: dict, payer: dict, provider_npi: str, requested_date: str | None) -> dict:
    """Record the original inquiry date only after exact response binding."""
    from app.insurance import prebooking, prebooking_requirements, prebooking_recovery
    if (not requested_date or not details.get("_prebooking_aetna_office_scope")
            or not aetna_fees.is_aetna_payer(payer.get("displayName") or "")
            or not provider_npi or (payload.get("provider") or {}).get("npi") != provider_npi
            or not prebooking_requirements.same_payer(payload, payer)
            or commercial.eligibility_errors(payload) or prebooking_recovery.warning_actions(payload)
            or not prebooking.matches_identity(payload, prebooking.fill_payer_name(payload, details))):
        return payload
    return {**payload, _REQUEST_DATE: requested_date}


def bind_retained_request(payload: dict, original: dict, details: dict, payer: dict,
                          provider_npi: str, day: str, verified_aliases: dict | None = None) -> dict:
    """Require the independently checksum-matched Stedi manager request in replay."""
    from app.insurance import prebooking
    encounter = original.get("encounter") or {}
    service = (encounter.get("dates") or {}).get("service") or {}
    scopes = encounter.get("services") or []
    original_payer = identity.normalized(original.get("payerId"))
    returned_payer = identity.normalized(payload.get("payerId"))
    aliases = verified_aliases or {}
    same_route = bool(original_payer and returned_payer and (original_payer == returned_payer
                     or aliases.get(original_payer) and aliases[original_payer] == aliases.get(returned_payer)))
    if (identity.birth_date(service.get("start")) != day
            or service.get("end") and identity.birth_date(service["end"]) != day
            or not scopes or any(row.get("system") != "STC" or row.get("value") not in {"30", "98"} for row in scopes)
            or not same_route
            or (original.get("provider") or {}).get("npi") != provider_npi
            or not prebooking.matches_identity(original, details)):
        return payload
    return bind_request(payload, details, payer, provider_npi, day)


def valid(payload: dict, terms: dict, day: str) -> bool:
    """A header echo is a snapshot, while explicit plan and benefit periods still bind."""
    from app.insurance import prebooking_cash
    coverage = terms.get("coverage_evidence") or {}
    returned = terms.get("returned_service_dates") or {}
    product = terms.get("plan_details") or {}
    try:
        snapshot = date.fromisoformat(returned.get("start") or "")
        visit = date.fromisoformat(day)
    except (TypeError, ValueError):
        return False
    return (payload.get(_REQUEST_DATE) == day and terms.get("service_date_matches") is False
            and snapshot < visit and (not returned.get("end") or returned["end"] == snapshot.isoformat())
            and snapshot.year == visit.year and coverage.get("status") == "ACTIVE"
            and bool(coverage.get("start")) and coverage["start"] <= snapshot.isoformat()
            and (not coverage.get("end") or day <= coverage["end"])
            and terms.get("active") is True and aetna_fees.category("Aetna", payer_fees.fee_schedule_products("Aetna", product)) == "commercial"
            and not prebooking_cash.public_program_reported(payload, product)
            and not any(terms.get(key) for key in ("source_errors", "coverage_dates_invalid",
                "coverage_status_conflict", "historical_only", "has_secondary", "reported_secondary_payer"))
            and terms.get("qmb_status") != "protected")


def _medical_source(row: dict, payload: dict, terms: dict) -> bool:
    """Associate unnamed financial rows only to a uniquely named active medical plan."""
    from app.insurance.stedi_benefits.fields import _stedi_entries, coverage_kind
    if row.get("plan_association") == "medical":
        return True
    index = row.get("plan_index")
    names = (terms.get("plan_details") or {}).get("names") or []
    if row.get("plan_association") != "unassigned" or type(index) is not int or len(names) != 1:
        return False
    active = {(entry.get("plan_index"), identity.normalized(entry.get("planCoverage") or entry.get("planCoverageDescription")))
              for entry in _stedi_entries(payload) if entry.get("code") == "status"
              and "30" in (entry.get("serviceTypeCodes") or [])
              and str(entry.get("status") or "").upper() in {"ACTIVE", "ACTIVE_COVERAGE"}
              and coverage_kind(entry, payload) == "medical"}
    return active == {(index, identity.normalized(names[0]))}


def advance(practice_id: str, payer: dict, payload: dict, benefits: dict, comparison: dict,
            price: dict, lines: list[dict], context: dict | None, details: dict, review: dict,
            day: str) -> dict | None:
    """One fixed current-payer copay may be a refundable arrival advance, not future liability."""
    from app.insurance import prebooking_collection, prebooking_invariants
    if (not office_scope(practice_id, lines, context) or not valid(payload, benefits, day)
            or not identity.patient_benefits_bound(comparison) or not network_participation.verified_in_network(benefits)
            or details.get("ecw_multiple_policies") or details.get("deposit_protected")
            or prebooking_collection.has_qmb_history(payload)
            or (review.get("billing_protection") or {}).get("status") == "qmb"
            or (review.get("billing_note") or {}).get("kind") in {"no_collection", "self_pay"}
            or (review.get("card_check") or {}).get("status") in {"conflict", "mismatch", "multiple_cards"}
            or payload.get("_prebooking_raw_conflicts") or payload.get("_prebooking_card_financial_conflict")
            or price.get("mode") != "services" or price.get("service_issues") or price.get("conditional")
            or len(price.get("lines") or []) != 1):
        return None
    try:
        policy = prebooking_collection.configured_policy(practice_id, payer["stediId"])
    except (DatabaseError, RuntimeError):
        return None
    if policy.get("mode") == "defer_to_claim":
        return None
    line = price["lines"][0]
    terms = line.get("benefits") or {}
    copay = terms.get("copay_cents")
    if (line.get("id") != lines[0]["id"] or line.get("code") != lines[0]["code"] or line.get("conditions")
            or not valid(payload, terms, day) or terms.get("network_status") != "in_network"
            or type(copay) is not int or not 0 < copay <= 100_000
            or terms.get("copay_period") not in {"", "VISIT", "27", "DAY", "7", "SERVICE", "PROCEDURE"}
            or str(terms.get("coinsurance_percent")) not in {"0", "0.0", "0.00"}
            or not (terms.get("deductible_applies") is False and terms.get("deductible_waiver_ids")
                    or terms.get("deductible_remaining_cents") == 0 and terms.get("deductible_id")
                    and terms.get("deductible_balance_scope") not in {"family_rule_unverified", "family_fallback", "conflict"})
            or any(terms.get(key) for key in ("unresolved_limit_ids", "diagnosis_unverified_ids", "excluded_service_evidence_ids",
                "network_conflict", "oop_remaining_conflict_ids", "oop_annual_conflict_ids"))
            or any(terms.get(key) == "required" for key in ("authorization_signal", "referral_signal"))):
        return None
    separate = terms.get("separate_copay_limit") is True
    cap = prebooking_invariants.separate_cap(terms, copay) if separate else terms.get("oop_remaining_cents")
    if type(cap) is not int or cap < 0 or separate and terms.get("copay_limit_relation") != "excluded":
        return None
    if not separate and terms.get("oop_balance_scope") in {"family_rule_unverified", "family_fallback", "conflict"}:
        return None
    # The actual date remains visible. An excluded copay bucket also makes
    # general medical OOP uncertainty immaterial to this single pure copay.
    returned = terms["returned_service_dates"]["start"]
    date_issue = f"Payer evidence covers service date {returned}; eligibility for the requested appointment on {day} needs verification."
    allowed_issues = {date_issue,
        "Verify the active clinic contract rate and exact plan mapping for this code, modifier and visit.",
        "Verify the payer plan category and active database fee for this code, modifier and visit."}
    if separate:
        allowed_issues.update({"Confirm the remaining individual out-of-pocket maximum.",
            "Confirm whether the family or individual out of pocket controls this service.",
            "Confirm which family out of pocket rule applies to this service."})
    if any(issue not in allowed_issues for issue in line.get("issues") or []):
        return None
    # Ordinary office planning may retain a descriptive referral question;
    # an affirmative requirement or a line-level blocker was rejected above.
    if terms.get("referral_signal") == "unknown":
        allowed_issues.add("Confirm the plan's referral requirement and, if required, that a referral is on file.")
    if terms.get("authorization_signal") == "unknown":
        allowed_issues.add("Confirm whether authorization applies to this service and, if required, that it is approved.")
    if any(issue not in allowed_issues for issue in terms.get("review_reasons") or []):
        return None
    options = terms.get("reported_options") or []
    copay_rows = [row for row in options if row.get("id") == terms.get("copay_id") and row.get("kind") == "copay"]
    coin_rows = [row for row in options if row.get("id") == terms.get("coinsurance_id") and row.get("kind") == "coinsurance"]
    if len(copay_rows) != 1 or len(coin_rows) != 1:
        return None
    if any(row.get("network") not in {"Y", "IN_NETWORK"} or row.get("service_type_code") != "98"
            or not _medical_source(row, payload, terms) or row.get("procedure_code") or row.get("diagnosis_scoped")
            or row.get("places_of_service") != ["11"] for row in [*copay_rows, *coin_rows]):
        return None
    note = str(copay_rows[0].get("payer_note") or "")
    if (copay_rows[0].get("amount_cents") != copay or str(coin_rows[0].get("percent")) not in {"0", "0.0", "0.00"}
            or not re.search(r"\bSpecialist Visit or Evaluation\b", note, re.I)
            or re.search(r"\b(?:virtual|telehealth|telemedicine|on.demand|remote|first|after|before|only|unless|except|frequency)\b", note, re.I)):
        return None
    allowed = line.get("allowed_cents")
    if type(allowed) is int and allowed >= 0 and (line.get("rate_resolution") or {}).get("status") == "RESOLVED":
        try:
            calculation = commercial.estimate([{"code": line["code"], "units": 1, "allowed_cents": allowed,
                "allowed_source": line.get("allowed_basis")}], {**terms, "requires_review": False,
                "review_reasons": [], "copay_remaining_cents": cap if separate else None},
                {"cost_share": "payer_returned", "prospective_accumulators": True})
        except commercial.CommercialError:
            return None
        amount = calculation["patient_cents"]
    else:
        # A sourced fixed copay is independently collectible under this policy
        # without inventing an allowance or declaring an insured liability.
        amount = min(copay, cap)
    payments = review.get("payments") or {}
    paid = payments.get("amount_cents") if payments.get("reference") else 0
    if (type(paid) is not int or paid < 0 or payments.get("amount_cents", 0)
            and not all(payments.get(key) for key in ("reference", "actor_id", "verified_at"))):
        return None
    if type(terms.get("oop_remaining_cents")) is int and terms["oop_remaining_cents"] > 0:
        amount = copay
    else:
        amount = max(0, amount - paid)
    return {"amount_cents": amount, "basis": "refundable_reference_advance", "components": None,
            "reason": f"Collect the payer-reported office copay as a refundable advance using Aetna's {returned} benefit snapshot and the applicable reported limit. Recheck the visit-date benefits and reconcile after claim processing."}
