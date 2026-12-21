"""Approved refundable out-of-network office advances from scoped evidence."""
from __future__ import annotations

from psycopg import Error as DatabaseError

from app.insurance import network_participation, prebooking_collection, prebooking_plan_identity
from app.logs.collection_audit import collection_event

_OFFICE_CODES = {str(code) for code in (*range(99202, 99206), *range(99212, 99216))}


def _approved_oon_office_component(result: dict, component: dict, practice_id: str, payer: dict,
                                   recovery: dict, selected: list[dict], reference: list[dict],
                                   payload: dict | None) -> int | None:
    """Bound a refundable office-only advance across both benefit tiers."""
    blocker = result.get("collection_blocker")
    if blocker not in (None, "ClinicForce could not establish coverage for every planned service.",
                       prebooking_collection.UNRESOLVED_SERVICE_LIMIT_BLOCKER):
        return None
    rows = (component.get("_pricing_scope") or {}).get("priced_rows") or {}
    office = [line for line in selected if line.get("code") in _OFFICE_CODES]
    if (len(office) != 1 or set(rows) != {office[0]["id"]}
            or component.get("qmb_protected") or component.get("cost_share_protected")
            or component.get("deposit_protected") or component.get("original_medicare")
            or component.get("plan_type") not in {"PPO", "POS", "EPO", "HMO"}):
        return None
    line = rows[office[0]["id"]]
    terms = line.get("benefits") or {}
    copay = terms.get("copay_cents")
    if (type(copay) is not int or copay <= 0 or terms.get("copay_period") not in {"VISIT", "27"}
            or str(terms.get("coinsurance_percent")) not in {"0", "0.0", "0.00"}
            or terms.get("deductible_applies") is True or terms.get("source_errors")
            or terms.get("separate_copay_limit") or terms.get("cost_share") in {"coinsurance", "cumulative"}
            or any(terms.get(f"{name}_signal") == "required" for name in ("authorization", "referral"))):
        return None
    options = terms.get("reported_options") or []
    selected_row = next((row for row in options if terms.get("copay_id") and row.get("id") == terms["copay_id"]), {})
    label = str(selected_row.get("payer_note") or "").strip().casefold()
    if (label not in {"specialist", "specialist visit", "specialist office visit", "physician office visit specialist"}
            or selected_row.get("network") != "OUT_OF_NETWORK"):
        return None
    applicable = [row for row in options if row.get("kind") == "copay" and row.get("service_type_code") == "98"
                  and row.get("procedure_code") in {None, "", office[0]["code"]}
                  and str(row.get("payer_note") or "").strip().casefold() == label]
    # The selected row can be the date-bound raw mirror. Prove both tiers
    # from one structured plan and schedule without inheriting its raw metadata.
    scopes = {}
    for row in applicable:
        dates = row.get("effective_dates") or {}
        if (row.get("plan_index") is not None and row.get("coverage_level") in {"INDIVIDUAL", "IND"}
                and (not dates or dates == selected_row.get("effective_dates"))):
            scope = (row["plan_index"], tuple(sorted(dates.items())))
            scopes.setdefault(scope, set()).add(row.get("network"))
    if (sum({"IN_NETWORK", "OUT_OF_NETWORK"} <= tiers for tiers in scopes.values()) != 1
            or any(row.get("amount_cents") != copay or row.get("time_period") not in {"VISIT", "27"}
                   or (row.get("places_of_service") and "11" not in row["places_of_service"])
                   or row.get("diagnosis_scoped") or row.get("quantity") for row in applicable)):
        return None
    balances = (terms.get("accumulator_evidence") or {}).get("oop") or {}
    caps = [(balances.get(tier) or {}).get(level) or {}
            for tier in ("in_network", "out_of_network") for level in ("individual", "family")]
    if any(type(cap.get("remaining_cents")) is not int or cap["remaining_cents"] < copay
           or cap.get("conflict") or cap.get("network_scope") != "tier" or not cap.get("evidence_ids") for cap in caps):
        return None
    fee = next((row for row in reference if row.get("code") == office[0]["code"]
                and row.get("units") == 1 and type(row.get("amount_cents")) is int), None)
    if not fee:
        return None
    projection = {**component, "coverage": result.get("coverage"), "patient_registration": result.get("patient_registration"),
                  "recovery_pending": result.get("recovery_pending"), "recovery_reason": result.get("recovery_reason"),
                  "financial_gaps": [gap for gap in component.get("financial_gaps") or [] if gap != "out_of_pocket"]}
    cap = min(copay, fee["amount_cents"], line["allowed_cents"] if type(line.get("allowed_cents")) is int else copay)
    return _approved_oon_office_reference(projection, practice_id, payer, recovery, office, [{**fee, "amount_cents": cap}],
                                          prebooking_plan_identity.corroborated_specialist_card(payload, copay))
def _approved_oon_office_reference(result: dict, practice_id: str, payer: dict, recovery: dict,
                                   selected: list[dict], reference: list[dict], payload: dict | None) -> int | None:
    """NMCT's 2026-12-18 limited prospective commercial office deposit approval.

    The fee reference funds a refundable advance; it is not the insurer's
    allowance or permission to balance bill. Facility, diagnostic, emergency,
    public-program and other protected or unresolved service scopes are excluded.
    """
    from app.insurance import identity
    from app.insurance.prebooking_knowledge import member_estimate_source
    gaps = set(result.get("financial_gaps") or [])
    if member_estimate_source(payer) and result.get("network_status") == "out_of_network":
        collection_event("prebooking_arrival_rule", stage="prebooking", source="payer_collection_guide",
                         outcome="rejected", reason_code="member_estimate_required_for_fee_only_advance")
        return None
    if (not network_participation.is_nmct_practice(practice_id) or len(selected) != 1 or len(reference) != 1
            or selected[0].get("code") not in _OFFICE_CODES or selected[0].get("units") != 1 or selected[0].get("modifiers")
            or result.get("place_of_service") != "11" or result.get("network_status") != "out_of_network"
            or (result.get("coverage") or {}).get("status") != "active_today" or not result.get("patient_registration")
            or not result.get("plan_name") or not result.get("network_evidence") or result.get("collection_blocker")
            or result.get("recovery_pending") or recovery.get("uncertain_submission")
            or recovery.get("stop_reason") in {"request_deadline", "tool_budget_exhausted"}
            or result.get("recovery_reason") == "uncertain_submission" or not "payer_allowance" in gaps
            or not gaps <= {"payer_allowance", "deductible", "cost_sharing"}
            or "cigna" in str(payer.get("displayName") or "").casefold()):
        return None
    if payload:
        from app.insurance.stedi_benefits.fields import _benefit_notes, _procedure, _stedi_entries
        import re
        restriction = re.compile(r"\b(?:do not collect|no (?:advance )?payment (?:is )?(?:due|required) at (?:the )?(?:time of service|visit)|"
                                 r"(?:advance collection|balance billing) (?:is )?(?:prohibited|not permitted)|"
                                 r"(?:member|patient) (?:is )?(?:cost[- ]share|billing) protected)\b", re.I)
        if any(payload.get(key) for key in ("_prebooking_card_financial_conflict", "_prebooking_raw_conflicts")):
            return None
        replies = [payload, *(payload.get("_service_payloads") or {}).values(), *(payload.get("_procedure_payloads") or {}).values()]
        for reply in replies:
            for row in _stedi_entries(reply):
                procedure = _procedure(row)
                if procedure and procedure != selected[0]["code"] or not procedure and not {"30", "98"}.intersection(row.get("serviceTypeCodes") or []):
                    continue
                notes = " ".join(_benefit_notes([row.get("messages"), row.get("additionalInformation")]))
                if restriction.search(notes):
                    return None
    scoped = result.get("_pricing_scope") or {}
    benefits, review = scoped.get("benefits") or {}, scoped.get("review") or {}
    if (benefits.get("active") is not True or benefits.get("service_date_matches") is False
            or not network_participation.verified_out_of_network(benefits)
            or not identity.patient_benefits_bound(scoped.get("comparison") or {})
            or any(benefits.get(key) for key in ("has_secondary", "reported_secondary_payer", "resolved_secondary",
                "source_errors", "coverage_status_conflict", "coverage_dates_invalid", "historical_only"))
            or benefits.get("qmb_status") == "protected" or (review.get("billing_protection") or {}).get("status") == "qmb"):
        return None
    line = (scoped.get("priced_rows") or {}).get(selected[0]["id"]) or {}
    terms, fee = line.get("benefits") or {}, reference[0]
    amount = fee.get("amount_cents")
    if (line.get("code") != selected[0]["code"] or line.get("units") != 1 or line.get("conditions")
            or terms.get("active") is not True or terms.get("network_status") != "out_of_network"
            or terms.get("source_errors") or terms.get("diagnosis_unverified_ids")
            or terms.get("separate_copay_limit") or terms.get("unresolved_limit_ids")
            or fee.get("code") != line["code"] or fee.get("units") != 1 or not fee.get("source")
            or type(amount) is not int or not 0 < amount <= 100_000_000
            or terms.get("copay_cents") == 0 and str(terms.get("coinsurance_percent")) in {"0", "0.0", "0.00"}
               and (terms.get("deductible_applies") is False or terms.get("deductible_remaining_cents") == 0)):
        return None
    # All applicable returned OON household limits must permit the advance.
    levels = ((terms.get("accumulator_evidence") or {}).get("oop") or {}).get("out_of_network") or {}
    caps = [row.get("remaining_cents") for row in levels.values()]
    if (not caps or any(type(value) is not int or value < amount for value in caps)
            or any(row.get("conflict") or not row.get("evidence_ids") for row in levels.values())
            or terms.get("oop_balance_scope") in {"family_rule_unverified", "conflict", "family_fallback"}
               and not {"individual", "family"} <= levels.keys()
            or type(terms.get("oop_remaining_cents")) is int and terms["oop_remaining_cents"] < amount):
        return None
    try:
        policy = prebooking_collection.configured_policy(practice_id, payer.get("stediId") or "")
    except (DatabaseError, RuntimeError, ValueError, TypeError):
        return None
    if policy.get("mode") in {"defer_to_claim", "collect_verified_copay"} or policy.get("allow_supported_oon_advance") is False:
        return None
    payment = review.get("payments") or {}
    paid = payment.get("amount_cents") if payment.get("reference") else 0
    return max(0, amount - paid) if type(paid) is int and paid >= 0 else None
