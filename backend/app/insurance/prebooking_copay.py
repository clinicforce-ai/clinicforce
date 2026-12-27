"""Project the selected benefit, never a different row with the same dollar amount."""
import re

from app.insurance import cpt_rules


def selected_row(terms: dict) -> dict:
    source = terms.get("copay_id")
    if not source or type(terms.get("copay_cents")) is not int:
        return {}
    rows = [row for row in terms.get("reported_options") or []
            if row.get("kind") == "copay" and row.get("id") == source]
    if len(rows) != 1 or rows[0].get("amount_cents") != terms["copay_cents"]:
        return {}
    return rows[0]


def scope(terms: dict, code: str) -> str | None:
    row = selected_row(terms)
    if not row or row.get("procedure_code") not in (None, "", code):
        return None
    note = str(row.get("payer_note") or "")
    service = cpt_rules.service_definition(code)
    if service["role"] == "diagnostic_test":
        if (row.get("procedure_code") == code or row.get("service_type_code") == service["service_type"]
                or re.search(r"\b(?:diagnostic|electrodiagnostic|nerve conduction|EMG|NCS)\b", note, re.I)):
            return "diagnostic"
    if service["group"] != "visit":
        return None
    specialist = bool(re.search(r"\bspecialist\b", note, re.I))
    primary = bool(re.search(r"\b(?:PCP|primary care)\b", note, re.I))
    if specialist and not primary:
        return "specialist"
    if primary and not specialist:
        return "primary_care"
    if specialist or re.search(r"\b(?:office|physician visit|phy visit)\b", note, re.I):
        return "office"
    return None


def office_advance(evidence: dict, review: dict | None) -> dict | None:
    """Use a separately supported copay when other cost sharing is still open."""
    from app.insurance.collection import multiple_policy_copay, visit_copay
    from app.insurance.benefit_review import selected_service_blocker

    benefits = evidence["benefits"]
    price = evidence["price_range"]
    rows = price["lines"]
    terms = rows[0]["benefits"]
    policy = evidence["collection_policy"]
    source = selected_row(terms)
    if (not benefits.get("service_date_matches") or not evidence.get("service_date")
            or benefits.get("original_medicare") or benefits.get("resolved_secondary")
            or benefits.get("network_conflict") or benefits.get("coverage_status_conflict")
            or benefits.get("qmb_status") == "protected" or evidence["billing_protection"].get("status") == "qmb"
            or policy.get("mode") not in {"collect_verified_copay", "collect_supported_advance"}
            or not all(policy.get(key) for key in ("approved_by", "approved_at", "reference"))
            or price.get("conditional") or price.get("service_issues") or rows[0].get("conditions")
            or selected_service_blocker("in_network", evidence["identity"], rows)
            or terms.get("service_coverage_confirmed") is not True
            or terms.get("active") is not True or not source
            or terms.get("source_errors") or terms.get("service_date_matches") is False
            or terms.get("coverage_dates_invalid") or terms.get("coverage_status_conflict")
            or terms.get("network_conflict")
            or terms.get("copay_cents") <= 0 or rows[0].get("modifiers")
            or terms.get("copay_period") != source.get("time_period")
            or source.get("procedure_code") not in (None, "", rows[0]["code"])
            or source.get("diagnosis_scoped") or source.get("quantity")
            or source.get("plan_association") == "supplementary"
            or type(terms.get("oop_remaining_cents")) is not int
            or terms["oop_remaining_cents"] <= 0
            or terms.get("copay_period") not in {"VISIT", "27", "DAY", "7"}
            or terms.get("cost_share") == "coinsurance"
            or terms.get("deductible_applies") is True and terms.get("deductible_remaining_cents") != 0
               and terms.get("cost_share_sequence") != "copay_first"
            or terms.get("qmb_status") == "protected"
            or terms.get("separate_copay_limit")
            or terms.get("network_status") != "in_network"
            or terms.get("oop_balance_scope") in {"conflict", "family_fallback", "family_rule_unverified"}
            or any(terms.get(key) for key in ("unresolved_limit_ids", "diagnosis_unverified_ids",
                    "copay_conflict_ids", "oop_remaining_conflict_ids", "service_noncovered_public",
                    "service_noncoverage_conflict", "excluded_service_evidence_ids", "historical_only"))
            or any(terms.get(key) == "required" for key in ("authorization_signal", "referral_signal"))):
        return None
    secondary = benefits.get("verified_commercial_secondary") is True
    evidence = {**evidence, "appointment_context": {"place_of_service": evidence["place_of_service"]}}
    if secondary:
        proposal = multiple_policy_copay.quote(evidence, review)
    else:
        if benefits.get("reported_secondary_payer"):
            return None
        if (terms.get("cost_share") != "cumulative" and terms.get("cost_share_sequence") != "copay_first"
                or not scope(terms, rows[0]["code"])):
            return None
        proposal = visit_copay.quote(evidence, review)
    if not proposal or proposal["amount_cents"] <= 0:
        return None
    return {"amount_cents": proposal["amount_cents"], "basis": "office_copay", "components": None,
            "_commercial_copay": secondary,
            "_copay_only": True,
            "reason": ("Collect the primary plan’s copay once, less verified payments. "
                       "The second plan may reduce the final balance. Refund any excess after both claims."
                       if secondary else "Collect the copay once, less verified payments. "
                       "Additional cost sharing follows the claim.")}
