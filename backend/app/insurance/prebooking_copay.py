"""Project the selected benefit, never a different row with the same dollar amount."""
import re

from app.insurance import cpt_rules, identity, insurance_product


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


def _medicare_specialist_advance(evidence: dict, review: dict | None) -> dict | None:
    """NMCT's fixed specialist advance requires agreement between the 271 and the plan."""
    from app.insurance.collection.requirements import requirement_blocker

    benefits = evidence["benefits"]
    price = evidence["price_range"]
    line = price["lines"][0]
    terms = line["benefits"]
    plan = benefits.get("plan_details") or {}
    protection = evidence["billing_protection"]
    day = evidence["service_date"]
    rule = terms.get("published_plan_rule") or {}
    source = selected_row(terms)
    copay = terms.get("copay_cents")
    # Scheduling questions are evaluated separately. Actual adverse requirements
    # still block the advance through requirement_blocker and contract_blocker.
    scheduling_questions = {
        "Confirm whether authorization applies to this service and, if required, that it is approved.",
        "Confirm the plan's referral requirement and, if required, that a referral is on file.",
    }
    if (not (insurance_product.is_medicare_advantage(plan.get("names")) or plan.get("medicare_ppo_evidence"))
            or protection.get("status") != "not_qmb" or protection.get("service_date") != day
            or protection.get("identity_binding") != evidence["identity"].get("binding")
            or not protection.get("reference") or not protection.get("verified_at")
            or evidence["place_of_service"] != "11" or requirement_blocker(evidence)
            or evidence["collection_policy"].get("mode") in {"defer_to_claim", "disabled"}
            or any(benefits.get(key) for key in ("has_secondary", "reported_secondary_payer", "historical_only",
                "source_errors", "coverage_dates_invalid", "coverage_status_conflict", "network_conflict"))
            or not rule.get("url") or not rule.get("effective_from", "") <= day <= rule.get("effective_to", "")
            or rule.get("office_specialist_copay_cents") != copay
            or type(copay) is not int or not 0 < copay <= 100_000
            or not source or source.get("service_type_code") != "98"
            or source.get("network") not in {"IN_NETWORK", "Y"}
            or source.get("coverage_level") not in {"INDIVIDUAL", "IND"}
            or source.get("time_period") not in {"", None, "VISIT", "27"}
            or source.get("places_of_service") and "11" not in source["places_of_service"]
            or scope(terms, line["code"]) != "specialist"
            or re.search(r"\b(?:pcp|primary care|telehealth|telemedicine|virtual)\b", str(source.get("payer_note") or ""), re.I)
            or terms.get("copay_period") != "VISIT" or terms.get("cost_share") != "copay"
            or str(terms.get("coinsurance_percent")) not in {"0", "0.0", "0.00"}
            or terms.get("deductible_applies") is not False
            or terms.get("requires_review") and not terms.get("review_reasons")
            or set(terms.get("review_reasons") or []) - scheduling_questions
            or line.get("units") != 1 or line.get("issues") or price.get("complete") is not True
            or terms.get("oop_remaining_cents") <= 0):
        return None
    paid = ((review or {}).get("payments") or {}).get("amount_cents", 0)
    if type(paid) is not int or paid < 0:
        return None
    return {"amount_cents": copay,
            "basis": "office_copay", "components": None,
            "reason": "Collect the verified specialist copay once in full. Reconcile after claim processing."}


def referral_blocks_copay(terms: dict) -> bool:
    """A scheduling prerequisite alone does not change the selected copay."""
    referral = (terms.get("requirements") or {}).get("referral") or {}
    if str(referral.get("status")).lower() in {"denied", "expired", "conflict"}:
        return True
    note = str(selected_row(terms).get("payer_note") or "")
    return bool(re.search(r"\b(?:only with|subject to|contingent on|without|unless|if) (?:a |an |the |valid |approved )*referral\b", note, re.I))


def _missing_oop(terms: dict) -> bool:
    """An omitted balance is different from a zero, conflicting or unassigned balance."""
    if (terms.get("oop_remaining_cents") is not None or terms.get("oop_balance_scope")
            or terms.get("copay_remaining_cents") is not None or terms.get("copay_family_remaining_cents") is not None
            or any(terms.get(key) for key in ("oop_id", "oop_remaining_conflict_ids", "oop_annual_conflict_ids",
                                              "separate_copay_limit", "family_oop_id", "family_oop_ids"))
            or terms.get("oop_annual_cents") == 0):
        return False
    for levels in ((terms.get("accumulator_evidence") or {}).get("oop") or {}).values():
        for level in levels.values():
            if (level.get("remaining_cents") is not None or level.get("accumulated_cents") is not None
                    or level.get("remaining_candidates_cents")
                    or level.get("conflict") or level.get("annual_cents") == 0):
                return False
    return True


def _refundable_copay(evidence: dict, review: dict | None, kind: str, medicare: bool) -> dict | None:
    """Collect only the selected visit copay, with reconciliation after adjudication."""
    from app.insurance.collection.requirements import requirement_blocker

    benefits = evidence["benefits"]
    price = evidence["price_range"]
    line = price["lines"][0]
    terms = line["benefits"]
    source = selected_row(terms)
    amount = terms["copay_cents"]
    policy = evidence["collection_policy"]
    payment = (review or {}).get("payments") or {}
    paid = payment.get("amount_cents", 0)
    # A retained 270 can date an active office response with no echoed service date.
    dated = (medicare and evidence["billing_protection"].get("verified_office_request_date")
             == evidence.get("service_date") and bool(evidence.get("service_date"))
             and benefits.get("service_date_matches") is None
             and terms.get("service_date_matches") is None)
    if (not evidence.get("allow_refundable_copay") or policy.get("mode") == "collect_verified_copay"
            or evidence["place_of_service"] != "11" or line.get("units") != 1
            or price.get("conditional") or price.get("service_issues") or requirement_blocker(evidence)
            or not _missing_oop(benefits) or not _missing_oop(terms)
            or not dated and (benefits.get("service_date_matches") is not True or terms.get("service_date_matches") is not True)
            or source.get("network") not in {"IN_NETWORK", "Y"}
            or source.get("coverage_level") not in {"INDIVIDUAL", "IND"}
            or source.get("places_of_service") and "11" not in source["places_of_service"]
            or terms.get("copay_period") not in {"VISIT", "27", "DAY", "7"}
            or str(terms.get("coinsurance_percent")) not in {"0", "0.0", "0.00"}
            or terms.get("deductible_applies") is True
            or terms.get("service_noncoverage_conflict") or terms.get("service_noncovered_public")
            or type(line.get("allowed_cents")) is not int or line["allowed_cents"] < amount
            or type(paid) is not int or paid < 0 or payment and not payment.get("reference")
            or (review or {}).get("billing_note")):
        return None
    if not medicare and insurance_product.classify((benefits.get("plan_details") or {}).get("names")) != "commercial":
        return None
    if paid >= amount:
        return {"amount_cents": 0, "basis": "office_copay", "components": None,
                "_copay_only": True, "_refundable_copay": True,
                "reason": "The visit copay is already paid. Reconcile after the claim and refund any excess."}
    return {"amount_cents": amount - paid, "basis": "office_copay", "components": None,
            "_copay_only": True, "_refundable_copay": True,
            "reason": f"Collect the {kind} copay once, less any payment already received. "
                      "The payer did not report the remaining out-of-pocket balance. "
                      "Reconcile after the claim and refund any excess."}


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
    day = evidence.get("service_date")
    plan = benefits.get("plan_details") or {}
    medicare = (insurance_product.is_medicare_advantage(plan.get("names"))
                or plan.get("medicare_ppo_evidence") or plan.get("medicare_hmo_evidence"))
    proof = evidence["billing_protection"]
    cleared = (proof.get("status") == "not_qmb" and proof.get("service_date") == day
               and proof.get("identity_binding") == evidence["identity"].get("binding")
               and proof.get("reference") and proof.get("verified_at"))
    coverage = benefits.get("coverage_evidence") or {}
    dated_request = (bool(day) and benefits.get("verified_office_request_date") == day
                     and benefits.get("service_date_matches") is None and benefits.get("active") is True
                     and not benefits.get("coverage_dates_invalid")
                     and coverage.get("status") not in {"INACTIVE", "EXPIRED", "FUTURE", "CONFLICT"}
                     and (not coverage.get("start") or coverage["start"] <= day)
                     and (not coverage.get("end") or day <= coverage["end"]))
    if (not (identity.patient_plan_applies(benefits, evidence["identity"], day) or dated_request)
            or benefits.get("original_medicare")
            or benefits.get("resolved_secondary") not in {None, "inactive_secondary"}
            or benefits.get("network_conflict") or benefits.get("coverage_status_conflict")
            or benefits.get("qmb_status") == "protected" or evidence["billing_protection"].get("status") == "qmb"
            or rows[0].get("conditions") or not identity.patient_benefits_bound(evidence["identity"])
            or any(benefits.get(key) for key in ("source_errors", "historical_only", "oop_remaining_conflict_ids"))
            or benefits.get("oop_remaining_cents") == 0
            or selected_service_blocker("in_network", evidence["identity"], rows)
            or terms.get("service_coverage_confirmed") is not True
            or terms.get("active") is not True or not source
            # Rows scoped to other services are retained for audit. Only an
            # excluded row used by this visit can invalidate the selected copay.
            or set(terms.get("excluded_service_evidence_ids") or ()) & {
                terms.get("copay_id"), *(terms.get("selected_benefit_ids") or ())}
            or terms.get("source_errors") or terms.get("service_date_matches") is False
            or terms.get("coverage_dates_invalid") or terms.get("coverage_status_conflict")
            or terms.get("network_conflict")
            or not 0 < terms.get("copay_cents") <= 100_000 or rows[0].get("modifiers")
            or source.get("procedure_code") not in (None, "", rows[0]["code"])
            or source.get("diagnosis_scoped") or source.get("quantity")
            or source.get("plan_association") == "supplementary"
            or terms.get("oop_remaining_cents") is not None
               and (type(terms["oop_remaining_cents"]) is not int or terms["oop_remaining_cents"] <= 0)
            or terms.get("copay_period") not in {"VISIT", "27", "DAY", "7", "", None}
            or terms.get("qmb_status") == "protected"
            or terms.get("network_status") != "in_network"
            or terms.get("oop_balance_scope") in {"conflict", "family_fallback", "family_rule_unverified"}
            or any(terms.get(key) for key in ("unresolved_limit_ids", "diagnosis_unverified_ids",
                    "copay_conflict_ids", "oop_remaining_conflict_ids", "service_noncovered_public",
                    "service_noncoverage_conflict", "historical_only"))
            or terms.get("authorization_signal") == "required"
            or referral_blocks_copay(terms)):
        return None
    if (terms.get("oop_remaining_cents") is not None and benefits.get("service_date_matches") is True and not price.get("conditional")
            and not price.get("service_issues") and (advance := _medicare_specialist_advance(evidence, review))):
        return advance
    if terms.get("copay_period") != source.get("time_period"):
        return None
    secondary = benefits.get("verified_commercial_secondary") is True
    evidence = {**evidence, "appointment_context": {"place_of_service": evidence["place_of_service"]}}
    if secondary:
        if terms.get("oop_remaining_cents") is None:
            return None
        proposal = multiple_policy_copay.quote(evidence, review)
    else:
        if benefits.get("reported_secondary_payer"):
            return None
        # Apply the clinic's single-visit rule to the selected payer row even
        # when the remaining estimate also includes coinsurance.
        kind = scope(terms, rows[0]["code"])
        specialist = kind == "specialist" and source.get("service_type_code") in {"BY", "96", "98"}
        if (kind not in {"office", "specialist"}
                or re.search(r"\b(?:pcp|primary care|telehealth|telemedicine|virtual|remote)\b",
                             str(source.get("payer_note") or ""), re.I)
                or not specialist and source.get("service_type_code") != "98"
                or policy.get("mode") in {"defer_to_claim", "disabled"}
                or source.get("network") not in {"IN_NETWORK", "Y"}
                   and not (specialist and source.get("network") in {"IN_AND_OUT_OF_NETWORK", "W"})
                or any(benefits.get(key) for key in ("has_secondary", "historical_only",
                    "source_errors", "coverage_dates_invalid", "medicare_part_b_secondary"))
                or (terms.get("published_plan_rule") and not policy and not medicare)):
            return None
        if medicare:
            # A date-bound protection check is independent of the payer's selected copay.
            # A contradictory published rule still requires reconciliation.
            from app.insurance.collection.requirements import requirement_blocker
            from app.insurance.collection.office_copay import positive_balance
            rule = terms.get("published_plan_rule") or {}
            if (not cleared or not specialist or evidence["place_of_service"] != "11"
                    or benefits.get("separate_copay_limit") or terms.get("separate_copay_limit")
                    or requirement_blocker(evidence)
                    or source.get("coverage_level") not in {"INDIVIDUAL", "IND"}
                    or source.get("places_of_service") and "11" not in source["places_of_service"]
                    or rule and rule.get("office_specialist_copay_cents") != terms["copay_cents"]):
                return None
            if terms.get("oop_remaining_cents") is not None and not positive_balance(terms, benefits):
                return None
            proposal = {"amount_cents": terms["copay_cents"]}
        if terms.get("oop_remaining_cents") is None:
            return _refundable_copay(evidence, review, kind, medicare)
        if not medicare:
            proposal = visit_copay.quote(evidence, review, clinic_visit_rule=True)
    if not proposal or proposal["amount_cents"] <= 0:
        return None
    return {"amount_cents": proposal["amount_cents"], "basis": "office_copay", "components": None,
            "_commercial_copay": secondary,
            "_copay_only": True,
            "reason": ("Collect the primary plan’s copay once in full. "
                       "The second plan may reduce the final balance. Refund any excess after both claims."
                       if secondary else "Collect the copay once in full. "
                       "Additional cost sharing follows the claim.")}


def diagnostic_copay_scope(rows: list[dict]) -> bool:
    for row in rows:
        terms = row.get("benefits") or {}
        if (terms.get("active") is not True or terms.get("network_status") != "in_network"
                or terms.get("copay_period") not in {"DAY", "VISIT", "7", "27"}
                or str(terms.get("coinsurance_percent")) not in {"0", "0.0", "0.00"}):
            return False
        selected = [item for item in terms.get("reported_options") or []
                    if item.get("id") == terms.get("copay_id") and item.get("kind") == "copay"]
        if len(selected) != 1:
            return False
        source = selected[0]
        if (source.get("network") not in {"IN_NETWORK", "Y"} or source.get("diagnosis_scoped")
                or source.get("procedure_code") and source["procedure_code"] != row.get("code")):
            return False
    return bool(rows)
