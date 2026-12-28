"""One encounter, one payment ledger, and independently scoped office and testing benefits."""
from app.insurance import identity, network_participation, prebooking_evidence, prebooking_scenarios, provider_specialty
from app.insurance.prebooking_reference_pricing import total_for_verified_coverage

_CONFLICTS = ("has_secondary", "reported_secondary_payer", "resolved_secondary", "source_errors",
              "coverage_status_conflict", "coverage_dates_invalid", "historical_only", "unresolved_limit_ids",
              "diagnosis_unverified_ids", "oop_remaining_conflict_ids", "separate_copay_limit",
              "excluded_service_evidence_ids", "service_noncovered_public", "service_noncoverage_conflict",
              "network_conflict", "deductible_conflict_ids", "copay_conflict_ids", "coinsurance_conflict_ids")
_GAPS = {"deductible", "out_of_pocket", "cost_sharing", "calculation_evidence", "clinic_rate", "service_coverage"}


def _office_rule(terms, fee, diagnostic, diagnostic_id, office_code, specialist):
    """Add a charge only for explicit procedure scope, never for another daily row."""
    copay, period = terms.get("copay_cents"), terms.get("copay_period")
    row = next((item for item in terms.get("reported_options") or []
                if item.get("id") == terms.get("copay_id") and item.get("kind") == "copay"), {})
    note = str(row.get("payer_note") or "").upper()
    shared_row = "OFFICE VISIT" in note and "DIAGNOSTIC MEDICAL PROCEDURE" in note
    specific = row.get("procedure_code") == office_code or shared_row or specialist and "SPECIALIST" in note
    if (row.get("procedure_code") not in (None, "", office_code) or row.get("diagnosis_scoped")
            or any(label in note for label in ("TELEHEALTH", "TELEMEDICINE", "PCP", "PRIMARY CARE"))
            or row.get("amount_cents", copay) != copay):
        return "unresolved", None
    if (not specific or not terms.get("copay_id") or terms.get("service_coverage_confirmed") is not True
            or terms.get("active") is not True or terms.get("network_status") != "in_network"
            or type(copay) is not int or not 0 <= copay <= fee
            or str(terms.get("coinsurance_percent")) not in {"0", "0.0", "0.00"}
            or terms.get("cost_share") in {"cumulative", "coinsurance"}
            or any(word in reason.lower() for reason in terms.get("review_reasons") or []
                   for word in ("conflict", "conditional", "visit-count", "differ", "exclusion"))):
        return "unresolved", None
    if terms.get("deductible_remaining_cents") != 0 and terms.get("deductible_applies") is not False:
        if period in prebooking_scenarios._VISIT_PERIODS and copay == diagnostic:
            return "shared_deductible_unknown", None
        return "unresolved", None
    if copay == 0:
        return "no_office_copay", 0
    if period in {"SERVICE", "PROCEDURE"} and terms["copay_id"] != diagnostic_id:
        return "separate", copay
    if period in prebooking_scenarios._VISIT_PERIODS and copay == diagnostic:
        return "shared", 0
    return "unresolved", None


def _nonbinding(terms, fee):
    if terms.get("oop_balance_scope") == "family_rule_unverified":
        return prebooking_evidence.nonbinding_family_bound(terms, "oop", fee) is not None
    return (terms.get("oop_balance_scope") not in {"family_fallback", "conflict"}
            and type(terms.get("oop_remaining_cents")) is int and terms["oop_remaining_cents"] >= fee)


def _safe(estimate, rows, details, missing_office):
    scope = estimate["_pricing_scope"]
    benefits = scope.get("benefits") or {}
    blocker = estimate.get("collection_blocker")
    if blocker and not (missing_office and blocker == "ClinicForce could not establish coverage for every planned service."):
        return False
    if (estimate.get("network_status") != "in_network" or not network_participation.verified_in_network(benefits)
            or not identity.patient_benefits_bound(scope.get("comparison")) or benefits.get("active") is not True
            or details.get("collection_blocker") or details.get("ecw_multiple_policies")
            or set(estimate.get("financial_gaps") or []) - _GAPS
            or any(estimate.get(key) for key in ("qmb_protected", "cost_share_protected", "deposit_protected", "original_medicare"))
            or benefits.get("qmb_status") == "protected" or any(benefits.get(key) for key in _CONFLICTS)
            or benefits.get("service_date_matches") is False):
        return False
    for row in rows.values():
        terms = row.get("benefits") or {}
        if (row.get("conditions") or row.get("modifiers") or row.get("units") != 1
                or terms.get("service_date_matches") is False or terms.get("service_coverage_confirmed") is False
                or any(terms.get(key) for key in _CONFLICTS)
                or any(terms.get(kind + "_signal") == "required" or
                       ((terms.get("requirements") or {}).get(kind) or {}).get("status") in {"denied", "pending", "expired", "conflict"}
                       for kind in ("referral", "authorization"))):
            return False
    return True


def project(estimate, lines, office, calculate, details, unresolved, provider):
    """Reprice the tests against the original evidence without another payer request."""
    scope = estimate["_pricing_scope"]
    if scope.get("combined_copay"):
        return not unresolved
    if unresolved - {"98"}:
        return False
    missing_office = unresolved == {"98"}
    rows = scope.get("priced_rows") or {}
    if (not rows or set(rows) != {row["id"] for row in lines}
            or set(scope["review"].get("selected_ids") or []) != set(rows)
            or not _safe(estimate, rows, details, missing_office)
            or {(row["code"], row["units"]) for row in lines}
               != {(row["code"], row["units"]) for row in estimate["lines"]}):
        return False
    tests = [row for row in lines if row != office]
    if len({row["code"] for row in lines}) != len(lines):
        return False
    diagnostic = calculate(tests)
    proof = diagnostic.get("_pricing_scope") or {}
    charge = proof.get("fixed_diagnostic_day_copay")
    if (type(charge) is not int or charge <= 0 or diagnostic.get("financial_gaps")
            or diagnostic.get("collection_blocker") or diagnostic["collection"].get("basis") != "diagnostic_day_copay"
            or diagnostic["collection"].get("amount_cents") != charge
            or diagnostic.get("patient_min_cents") != charge or diagnostic.get("patient_max_cents") != charge):
        return False
    test_rows = proof["priced_rows"]
    if any(test_rows.get(row["id"], {}).get("benefits", {}).get("copay_cents") != charge
           or rows[row["id"]]["benefits"].get("copay_cents") != charge
           or rows[row["id"]]["benefits"].get("copay_period") not in prebooking_scenarios._VISIT_PERIODS
           or rows[row["id"]]["benefits"].get("copay_id") != test_rows[row["id"]]["benefits"].get("copay_id")
           for row in tests):
        return False
    office_row = rows[office["id"]]
    terms = office_row["benefits"]
    fee = total_for_verified_coverage(lines, rows, scope["benefits"], True)
    if missing_office:
        # The broader estimate may lack an office response. Preserve only
        # the independently priced testing component and its original caps.
        if any(row["benefits"].get("oop_remaining_cents") == 0 for row in rows.values()):
            return False
        rule, extra = "unresolved", None
    else:
        if (fee is None or fee != estimate.get("allowed_total_cents")
                or not all(_nonbinding(row["benefits"], fee) for row in rows.values())):
            return False
        diagnostic_id = test_rows[tests[0]["id"]]["benefits"]["copay_id"]
        specialist = provider_specialty.office_role(provider.get("roles") or []) == "specialist"
        rule, extra = _office_rule(terms, office_row["allowed_cents"], charge, diagnostic_id, office["code"], specialist)
    payment = (scope.get("review") or {}).get("payments") or {}
    paid = payment.get("amount_cents", 0)
    if type(paid) is not int or paid < 0 or paid and not payment.get("reference"):
        return False
    amount = charge + (extra or 0)
    arrival = amount if all((row["benefits"].get("oop_remaining_cents") or 0) > 0 for row in test_rows.values()) else max(0, amount - paid)
    scope["combined_copay"] = {"diagnostic_cents": charge, "office_cents": None if missing_office else terms.get("copay_cents"),
        "office_rule": rule, "arrival_cents": arrival, "office_code": office["code"]}
    full = extra is not None
    fact = {"shared": "The office evaluation and EMG/NCS share one daily copay.",
            "shared_deductible_unknown": "The payer lists one daily copay for the office visit and testing. The office deductible rule is unresolved.",
            "separate": "The specialist office copay applies separately from the daily diagnostic copay.",
            "no_office_copay": "The office evaluation has no additional cost sharing.",
            "unresolved": "The diagnostic copay applies once. Additional specialist office cost sharing is unresolved."}[rule]
    estimate["collection"] = {"basis": "diagnostic_day_copay", "amount_cents": arrival, "reason": fact, "office_copay_rule": rule,
                              "components": None}
    estimate.update(estimate_status="conditional", patient_min_cents=amount if full else None,
                    patient_max_cents=amount if full else None, plan_total_cents=None,
                    financial_gaps=[] if full else ["deductible" if rule == "shared_deductible_unknown" else "cost_sharing"])

    if missing_office:
        estimate["financial_gaps"] = ["service_coverage", "cost_sharing"]
        for line in estimate["lines"]:
            if line["code"] == office["code"]:
                line.update(benefits={}, patient_cents=None, allowed_cents=None, rate_source=None)
        scope["priced_rows"] = {**rows, office["id"]: {**office_row, "benefits": {}}}
    def relevant(item):
        return not item.startswith((
            "The insurer did not return enough applicable benefit terms", "Separate medical and supplementary coverage",
            "Resolve the preceding service", "Confirm the remaining individual deductible",
            "Confirm the remaining individual out-of-pocket"))

    for line in estimate["lines"]:
        line.update(patient_cents=extra if line["code"] == office["code"] and rule != "shared" else None,
                    issues=[item for item in line.get("issues") or [] if relevant(item)])
    estimate["issues"] = [item for item in estimate.get("issues") or [] if relevant(item)]
    return True
