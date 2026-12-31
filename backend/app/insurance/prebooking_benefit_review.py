"""Identify material and display-only evidence gaps without guessing plan terms."""

from __future__ import annotations
from app.insurance import identity, network_participation
from app.logs.collection_audit import collection_event


def material_line_issues(row: dict, collection: dict) -> list[str]:
    """Annual-limit disclosure cannot change an independently supported fixed copay."""
    from app.insurance.benefit_review import annual_oop_conflict_with_known_remaining
    terms = row.get("benefits") or {}
    issues = row.get("issues") or []
    if (collection.get("basis") == "office_copay" and type(collection.get("amount_cents")) is int
            and collection["amount_cents"] > 0 and row.get("units") == 1):
        return [issue for issue in issues if not annual_oop_conflict_with_known_remaining(issue, terms)]
    return issues


def _money(cents: int) -> str:
    dollars, pennies = divmod(cents, 100)
    return f"${dollars:,}.{pennies:02d}"


def annual_limit_disclosure(issue: str, terms: dict) -> str:
    """Describe the actual disputed annual rows and independently confirmed balance."""
    ids = set(terms.get("oop_annual_conflict_ids") or [])
    rows = [row for row in terms.get("reported_options") or []
            if row.get("id") in ids and row.get("kind") == "out_of_pocket"
            and row.get("coverage_level") in {"IND", "INDIVIDUAL"}
            and row.get("time_period") in {"23", "CALENDAR_YEAR", "22", "SERVICE_YEAR"}
            and type(row.get("amount_cents")) is int and row["amount_cents"] >= 0]
    tiers = {"IN_NETWORK": "in-network", "Y": "in-network", "YES": "in-network",
             "OUT_OF_NETWORK": "out-of-network", "N": "out-of-network", "NO": "out-of-network",
             "IN_AND_OUT_OF_NETWORK": "combined in/out-of-network", "W": "combined in/out-of-network"}
    if len({row["amount_cents"] for row in rows}) > 1:
        service_varies = len({(row.get("service_type_code"), row.get("procedure_code")) for row in rows}) > 1
        periods_vary = len({row.get("time_period") for row in rows}) > 1
        plans_vary = len({(row.get("plan_index"), row.get("plan_name")) for row in rows}) > 1
        choices: dict[str, dict[int, set[str]]] = {}
        for row in rows:
            label = tiers.get(row.get("network"), "unspecified network")
            if service_varies:
                code, stc = row.get("procedure_code"), row.get("service_type_code")
                label += f" CPT {code}" if code else {"30": " general medical", "98": " office visit", "BY": " professional visit"}.get(stc, f" service category {stc}")
            if periods_vary:
                label += " benefit year" if row.get("time_period") in {"22", "SERVICE_YEAR"} else " calendar year"
            if plans_vary:
                label += f" ({row.get('plan_name') or 'different reported plan'})"
            inquiry = "general check" if str(row['id']).startswith("primary:") else "service check"
            choices.setdefault(label, {}).setdefault(row["amount_cents"], set()).add(inquiry)
        descriptions = []
        for label, amounts in choices.items():
            different_sources = len({tuple(sorted(sources)) for sources in amounts.values()}) > 1
            values = [f"{_money(amount)} ({'/'.join(sorted(sources))})" if different_sources else _money(amount)
                      for amount, sources in sorted(amounts.items())]
            descriptions.append(f"{label} {' vs '.join(values)}" if len(values) > 1 else f"{label} {values[0]}")
        explanation = f"Payer-reported annual individual out-of-pocket limits ({', '.join(descriptions)})."
    else:
        # Older projections may lack the original matching rows. Preserve the
        # known axes of conflict rather than inventing amounts.
        explanation = issue.split(". ", 1)[0].rstrip(".") + "."
    tier = tiers.get(str(terms.get("network_status") or "").upper(), "applicable")
    return f"{explanation} Confirmed {tier} remaining {_money(terms['oop_remaining_cents'])} supports the office copay."


def _display_issue(issue: str) -> str:
    if issue.startswith("Please enter rate for CPT "):
        return issue.replace("Please enter rate for CPT ", "No fee found for CPT ").replace(" from the ", " in the ")
    return issue


def display_line_issues(row: dict, collection: dict) -> list[str]:
    """Preserve the specific annual-limit evidence without a redundant verification request."""
    material = material_line_issues(row, collection)
    issues = [issue if issue in material else annual_limit_disclosure(issue, row.get("benefits") or {})
              for issue in row.get("issues") or []]
    if (collection.get("basis") == "independent_component" and collection.get("amount_cents")
            and (row.get("benefits") or {}).get("copay_cents") == collection["amount_cents"]):
        from app.insurance import cpt_rules
        if cpt_rules.service_definition(row.get("code"))["group"] == "visit":
            issues = [issue for issue in issues if issue != "Resolve the preceding service before allocating the remaining visit balances."]
    return [_display_issue(issue) for issue in issues]


def prospective_pricing_issues(issues: list[str], payload: dict, payer: dict, benefits: dict, comparison: dict) -> list[str]:
    """A verified prospective payer route does not depend on an eCW appointment mapping."""
    from app.insurance.prebooking_requirements import same_payer

    if (benefits.get("active") is True and benefits.get("service_date_matches") is not False
            and identity.patient_benefits_bound(comparison) and same_payer(payload, payer)
            and (network_participation.verified_in_network(benefits) or network_participation.verified_out_of_network(benefits))):
        if payload.get("_prebooking_registration_address_changed"):
            issues = [*issues, "The payer returned an updated address for the matched member."]
        obsolete = {"This practice has no approved Stedi payer mapping for this appointment's eCW coverage."}
        if benefits.get("network_source") == "clinic_library_contract" and network_participation.verified_in_network(benefits):
            obsolete.add("This practice has no single verified provider-network record for this eCW provider and location.")
        return [issue for issue in issues if issue not in obsolete]
    return issues


def display_estimate_issues(issues: list[str], gaps: list[str]) -> list[str]:
    """A missing clinic allowance is not an insufficient payer-benefits finding."""
    issues = [_display_issue(issue) for issue in issues]
    if set(gaps) == {"clinic_rate"}:
        return [issue for issue in issues if issue not in {
            "The insurer did not return enough applicable benefit terms to calculate the patient share.",
            "ClinicForce did not complete the selected service price calculation, so no patient share was shown.",
        }]
    return issues

def remaining_price_gap(benefits: dict, collection: dict, rows: dict) -> str:
    from app.insurance.prebooking_evidence import ESTIMATION_REFERENCE_BASES

    if benefits.get("active") is not True or benefits.get("service_date_matches") is False:
        return "service_coverage"
    if (collection.get("basis") == "office_copay" and type(collection.get("amount_cents")) is int
            and collection["amount_cents"] > 0 and any(row.get("allowed_basis") in ESTIMATION_REFERENCE_BASES
            or row.get("allowed_cents") is None for row in rows.values())):
        return "clinic_rate"
    return "calculation_evidence"


def arrival_candidate(estimate: dict | None, gaps: set[str]) -> dict | None:
    """Expose only validated, independently collectible fixed advances.

    A missing full-liability deductible or contracted service price can be
    immaterial to this supported copay. Protection, service, product, network,
    diagnosis, and conflicting copay/OOP gaps are never bypassed here.
    """
    result = estimate or {}
    collection = result.get('collection') or {}
    cents, basis = collection.get('amount_cents'), collection.get('basis')
    scope = result.get('_pricing_scope') or {}
    benefits = scope.get('benefits') or {}
    rows = list((scope.get('priced_rows') or {}).values())
    office_floor = rows[0].get('arrival_office_scope_floor') if len(rows) == 1 else None
    floor_verified = bool(office_floor and basis in {'office_copay', 'invariant_service_share'}
                          and type(cents) is int and type(office_floor.get('minimum_cents')) is int
                          and type(office_floor.get('maximum_cents')) is int
                          and 0 <= cents <= office_floor['minimum_cents'])
    zero_verified = bool(floor_verified and basis == 'invariant_service_share'
                         and office_floor['minimum_cents'] == office_floor['maximum_cents'] == cents == 0)
    permitted_gaps = {'deductible', 'clinic_rate', 'payer_allowance'}
    if floor_verified:
        permitted_gaps |= {'out_of_pocket', 'cost_sharing'}
    if (type(cents) is not int or cents <= 0 and not zero_verified or not gaps
            or result.get('collection_blocker') or result.get('qmb_protected') or result.get('cost_share_protected')
            or benefits.get('active') is not True or benefits.get('service_date_matches') is False
            or not identity.patient_benefits_bound(scope.get('comparison') or {})
            or not (network_participation.verified_in_network(benefits) or network_participation.verified_out_of_network(benefits))
            or collection.get('decision') in {'deferred', 'deposit', 'protected', 'self_pay'}
            or any(benefits.get(key) for key in ('has_secondary', 'reported_secondary_payer', 'source_errors',
                         'coverage_dates_invalid', 'coverage_status_conflict', 'historical_only'))
            or not gaps <= permitted_gaps
            or basis not in {'office_copay', 'diagnostic_day_copay', 'invariant_service_share'}):
        return None
    return {'rule': 'rule_1', 'basis': basis, 'amount_cents': cents,
            'remaining_liability_gaps': sorted(gaps), 'insurance_liability_resolved': zero_verified}


def copay_preview(current: dict | None, candidate: dict | None) -> dict | None:
    """Publish only the independently supported component during financial research."""
    if not candidate or candidate["basis"] not in {"office_copay", "diagnostic_day_copay"}:
        return None
    lines = current.get("lines") or []
    if len(lines) != 1:
        return None
    terms = lines[0].get("benefits") or {}
    scope = terms.get("copay_scope")
    amount = candidate["amount_cents"]
    if (scope not in {"office", "specialist", "diagnostic"} or type(amount) is not int or amount <= 0
            or amount != terms.get("copay_cents") or type(terms.get("oop_remaining_cents")) is not int
            or terms["oop_remaining_cents"] <= 0):
        return None
    return {"amount_cents": amount, "scope": scope}


def accept_arrival(candidate: dict | None, rule: str) -> dict | None:
    if not candidate or rule != candidate['rule']:
        return None
    collection_event('prebooking_arrival_rule', stage='financial_evidence', source='calculator',
                     outcome='accepted', basis=candidate['basis'], amount_cents=candidate['amount_cents'],
                     tool_arguments={'rule': rule})
    return candidate


def unresolved_zero_component(current: dict) -> bool:
    """A zero copay alone does not establish an overall collection decision."""
    collection = current.get("collection") or {}
    low, high = current.get("patient_min_cents"), current.get("patient_max_cents")
    return (collection.get("amount_cents") == 0
            and collection.get("basis") in {"office_copay", "independent_component", "diagnostic_day_copay", "covered_oon_share"}
            and (type(low) is not int or low != high or current.get("estimate_status") == "needs_review"))


def public_noncoverage(current: dict | None) -> bool:
    """All selected planned lines have a validated applicable public exclusion."""
    current = current or {}
    scope = current.get("_pricing_scope") or {}
    rows = scope.get("priced_rows") or {}
    selected = set((scope.get("review") or {}).get("selected_ids") or [])
    benefits = scope.get("benefits") or {}
    return (current.get("network_status") == "out_of_network" and bool(rows) and set(rows) == selected
            and network_participation.verified_out_of_network(benefits)
            and identity.patient_benefits_bound(scope.get("comparison") or {}) and benefits.get("active") is True
            and benefits.get("service_date_matches") is not False
            and not any(benefits.get(key) for key in ("has_secondary", "reported_secondary_payer", "coverage_status_conflict",
                                                      "coverage_dates_invalid", "source_errors", "historical_only"))
            and not any(current.get(key) for key in ("deposit_protected", "qmb_protected", "cost_share_protected", "original_medicare"))
            and all((row.get("benefits") or {}).get("service_noncovered_public") is True
                    and (row.get("benefits") or {}).get("service_coverage_confirmed") is False for row in rows.values()))


def supported_collection(current: dict) -> bool:
    collection = current.get("collection") or {}
    amount, basis = collection.get("amount_cents"), collection.get("basis")
    if type(amount) is not int or amount < 0 or collection.get("decision") == "deferred" or unresolved_zero_component(current):
        return False
    if basis in {"clinic_claim_deferral", "clinic_identity_deferral", "clinic_price_unavailable_deferral",
                 "provisional_service_plan", "needs_review", "out_of_network_service_excluded"}:
        return False
    if basis == "claim_after_service":
        return (current.get("patient_min_cents") == current.get("patient_max_cents") == 0
                and not current.get("financial_gaps") and not current.get("collection_blocker"))
    return True


def completeness(estimate: dict | None) -> dict[str, list[str] | bool]:
    current = estimate or {}
    missing = set()
    conflicts = set()
    for line in current.get("lines") or []:
        terms = line.get("benefits") or {}
        accumulators = terms.get("accumulator_evidence") or {}
        for kind in ("oop", "deductible"):
            if terms.get(f"{kind}_balance_scope") == "family_rule_unverified":
                missing.add(f"applicable_{kind}_family_rule")
        for kind, tiers in accumulators.items():
            for tier, levels in tiers.items():
                for level, amounts in levels.items():
                    scope = f"{kind}_{tier}_{level}"
                    if amounts.get("conflict"):
                        conflicts.add(scope)
                    if amounts.get("remaining_cents") is not None and amounts.get("annual_cents") is None:
                        missing.add(f"{scope}_annual")
        if current.get("network_status") in {"in_network", "out_of_network"}:
            if terms.get("oop_remaining_cents") is not None and terms.get("oop_annual_cents") is None:
                missing.add("applicable_oop_annual")
            if (terms.get("deductible_remaining_cents") is not None and terms.get("deductible_annual_cents") is None
                    and terms.get("deductible_applicability") != "DOES_NOT_APPLY"):
                missing.add("applicable_deductible_annual")
    return {"missing_fields": sorted(missing), "conflicting_accumulators": sorted(conflicts),
            "insured_estimate_resolved": type(current.get("patient_min_cents")) is int
            and current.get("patient_min_cents") == current.get("patient_max_cents")
            and not {"payer_allowance", "diagnosis_applicability"}.intersection(current.get("financial_gaps") or []),
            "collection_supported": supported_collection(current)}


def finish_recovery(current, recovery, documents, diagnostics, evidence, generic_categories,
                    secondary_contact, uncertain, execution):
    if current is None:
        return
    current["benefit_review"] = {
        **completeness(current), "stop_reason": recovery.stop_reason,
        "plan_research": diagnostics.get("plan_research"), "plan_identity": diagnostics.get("plan_identity"),
        "document_rules": list((evidence.get("_prebooking_document_rules") or {}).values()),
        "public_rate_research": documents.rate_status,
        "historical_claim_research": (documents.claim_evidence or {}).get("status"),
        "home_benefit_research": getattr(documents, "home_review", None),
        "diagnostic_history": documents.claim_evidence if (documents.claim_evidence or {}).get("status") == "diagnostic_history_reviewed" else None,
        "equivalent_procedure_responses": sorted(generic_categories),
        "home_plan_checks": list((evidence.get("_prebooking_home_checks") or {}).values()),
    }
    current["coordination_status"] = diagnostics.get("secondary_status") or diagnostics.get("coordination_status")
    if secondary_contact:
        current["_secondary_contact"] = secondary_contact
    current["_financial_recovery"] = {
        "uncertain_submission": uncertain or bool(execution and "uncertain" in execution.transaction_states.values()),
        "attempts": recovery.attempts, "stop_reason": recovery.stop_reason,
    }


_ELIGIBILITY_DEPENDENCIES = {
    "patient_identity", "dependent_identity", "birth_date_mismatch", "identity_not_found", "identity_conflict",
    "identity_source_unavailable", "payer_identity_conflict", "provider_configuration", "provider_access",
    "payer_route", "payer_unsupported", "payer_rejected", "payer_restricted", "request_rejected",
    "uncertain_submission", "unsubmitted_request", "payer_unavailable", "throttled", "eligibility_disabled", "visit_date",
    "evidence_fields_omitted", "incomplete_payer_evidence", "member_format",
}


def mark_unresolved_eligibility(result: dict) -> bool:
    """Record a zero collection hold after eligibility recovery; liability remains unknown."""
    collection = result["collection"]
    coverage = result.get("coverage") or {}
    if (collection.get("decision") != "deferred" or not (
            coverage.get("status") in {"payer_rejected", "inactive_today"} or
            coverage.get("status") in {"needs_review", "active_today"} and result.get("recovery_reason") in _ELIGIBILITY_DEPENDENCIES)):
        return False
    collection.update(amount_cents=0, basis="eligibility_inactive" if coverage.get("status") == "inactive_today" else "eligibility_unresolved", decision="hold",
                      estimated_patient_responsibility_cents=None,
                      reason="Withhold collection until current applicable coverage can be established. Patient responsibility is unknown. " +
                          (coverage.get("message") or "Coverage is unresolved."))
    result.update(estimate_status="needs_review", patient_min_cents=None, patient_max_cents=None)
    return True


def eligibility_recovery_details(details: dict) -> dict:
    """Expose only the verification outcomes, never the underlying identifiers."""
    outcomes = {source: details[f"_prebooking_{source}_recovery_outcome"] for source in
                ("identity", "route", "provider", "discovery", "member_id") if details.get(f"_prebooking_{source}_recovery_outcome")}
    if (outcomes.get("identity") in {"missing", "conflict", "unavailable"}
            and not (details.get("given_name") and details.get("family_name"))):
        outcomes.setdefault("discovery", "verified_demographics_required")
    return outcomes


def missing_identity_names(details: dict, failure: str) -> list[str]:
    """Request only the names still absent after applicable electronic searches."""
    if (not details.get("member_id") or not details.get("birth_date")
            or failure not in {"identity_not_found", "identity_source_unavailable", "patient_identity", "payer_route"}
            or details.get("_prebooking_identity_recovery_outcome") == "conflict"
            or details.get("_prebooking_payer_identity_conflict")):
        return []
    return [field for field in ("given_name", "family_name") if not details.get(field)]


def patient_identity_question_fields(details: dict, failure: str, coverage: dict, payload: dict, patient_self_service: bool) -> dict:
    from app.insurance import prebooking_rejections

    active = coverage["status"] == "active_today"
    offer = not patient_self_service and not active and (coverage["status"] == "inactive_today" or needs_patient_card(details, failure))
    names = missing_identity_names(details, failure) if offer else []
    question = ("Enter the missing patient name to continue insurance discovery. A card upload is optional." if names else
                "Which insurer and member ID are printed on your current insurance card?" if not active and (
                    coverage["status"] == "inactive_today" or not details["member_id"] or
                    prebooking_rejections.codes(payload) & prebooking_rejections.IDENTITY_CODES and needs_patient_card(details, failure)) else None)
    return {"offer_patient_card": offer, "patient_question": question, "required_patient_identity_fields": names}


def needs_patient_card(details: dict, failure: str) -> bool:
    identity_outcome = details.get("_prebooking_identity_recovery_outcome")
    if details.get("_prebooking_payer_identity_conflict") or identity_outcome in {"missing", "conflict"}:
        return True
    if identity_outcome == "matched":
        return False
    if identity_outcome == "unavailable":
        return not (details.get("given_name") and details.get("family_name"))
    return failure in {"patient_identity", "dependent_identity"} or not (details.get("given_name") and details.get("family_name"))
