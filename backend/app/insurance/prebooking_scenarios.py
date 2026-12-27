"""Cost-sharing alternatives for a bounded, refundable arrival advance."""
from __future__ import annotations

from app.insurance import identity, network_participation, prebooking_invariants, prebooking_percentage_floor, prebooking_verified_answers
from app.insurance.collection.requirements import _cleared_with_source

_VISIT_PERIODS = {"VISIT", "27", "DAY", "7"}
_FINANCIAL_ISSUES = {
    "Resolve the preceding service before allocating the remaining visit balances.",
    "Remaining individual deductible and out-of-pocket values are required.",
    "The applicable remaining out-of-pocket balance is required.",
}

_WORKFLOW_QUESTIONS = {
    "authorization": "Confirm whether authorization applies to this service and, if required, that it is approved.",
    "referral": "Confirm the plan's referral requirement and, if required, that a referral is on file.",
}


def _projection(line: dict, rules: dict, *, shared: bool = False, omit_copay: bool = False) -> dict | None:
    terms = line.get("benefits") or {}
    cap = terms.get("oop_remaining_cents")
    if (type(cap) is not int or cap <= 0 or not terms.get("oop_id")
            or terms.get("oop_balance_scope") in {"family_rule_unverified", "family_fallback", "conflict"}
            or any(terms.get(key) for key in ("oop_remaining_conflict_ids", "oop_annual_conflict_ids",
                "separate_copay_limit", "excluded_service_evidence_ids", "historical_only",
                "reported_secondary_payer", "resolved_secondary"))
            or terms.get("network_status") != "in_network"
            or (terms.get("coverage_evidence") or {}).get("status") not in {None, "ACTIVE"}
            or line.get("conditions") or not line.get("rate_source")
            or (line.get("rate_resolution") or {}).get("status") != "RESOLVED"
            or any(issue not in _FINANCIAL_ISSUES and not issue.startswith(prebooking_invariants._ARITHMETIC_REASONS)
                   for issue in line.get("issues") or [])
            or any(((terms.get("requirements") or {}).get(kind) or {}).get("status") in {"pending", "expired", "denied"}
                   for kind in ("authorization", "referral"))):
        return None
    requirements = terms.get("requirements") or {}
    if any((terms.get(f"{kind}_signal") == "required" or (requirements.get(kind) or {}).get("required") == "required")
           and not _cleared_with_source(requirements.get(kind) or {}) for kind in _WORKFLOW_QUESTIONS):
        return None
    # The amount uses known coverage and cost sharing. An unanswered question
    # about approval is retained separately, as in the shared visit calculator.
    workflow_questions = {question for kind, question in _WORKFLOW_QUESTIONS.items()
                          if terms.get(f"{kind}_signal") in {None, "unknown"}
                          and (requirements.get(kind) or {}).get("required") in {None, "unknown"}}
    reasons = terms.get("review_reasons") or []
    projected = {**terms, "review_reasons": [reason for reason in reasons if reason not in workflow_questions]}
    if reasons:
        projected["requires_review"] = bool(projected["review_reasons"])
    if shared:
        projected["deductible_applies"] = False
    if omit_copay:
        projected["copay_cents"] = 0
    proof = prebooking_invariants.collection_outcomes(projected, line, rules)
    if proof is None or "oop" in proof["bounded_missing_balances"]:
        return None
    return proof


def _scenario(lines: list[dict], minimum: int, maximum: int, proofs: list[dict]) -> dict:
    return {"minimum_cents": minimum, "maximum_cents": maximum,
            "basis": ("contracted" if all(line["allowed_basis"] in prebooking_invariants._EXACT_RATE_BASES
                                        for line in lines) else "reference"),
            "service_ids": [line["id"] for line in lines],
            "rate_bases": sorted({line["allowed_basis"] for line in lines}),
            "benefit_evidence_ids": list(dict.fromkeys(
                evidence for proof in proofs for evidence in proof["benefit_evidence_ids"]))}


def alternatives(price: dict, rules: dict) -> list[dict]:
    """Evaluate a selected service or a bundle sharing a verified OOP bucket."""
    lines = price.get("lines") or []
    if (price.get("mode") != "services" or price.get("service_issues") or price.get("conditional")
            or not 1 <= len(lines) <= 30 or len({line.get("id") for line in lines}) != len(lines)
            or not all(line.get("id") for line in lines)):
        return []
    line_rules = [line.get("_arrival_scenario_rules") or rules for line in lines]
    individual = [_projection(line, rule) for line, rule in zip(lines, line_rules)]
    if len(lines) == 1:
        proof = individual[0]
        if proof and proof["minimum_cents"] > 0:
            return [_scenario(lines, proof["minimum_cents"], proof["maximum_cents"], [proof])]
        # With explicit zero copay, a positive percentage and every possible
        # OOP ceiling above the selected allowance, the percentage is a
        # mathematical floor even when the household deductible is unresolved.
        floor = prebooking_percentage_floor.percentage_reference_floor(price)
        if floor:
            return [_scenario(lines, floor["amount_cents"], floor["allowed_cents"],
                              [{"benefit_evidence_ids": floor["benefit_evidence_ids"]}])]
        return []
    terms = [line.get("benefits") or {} for line in lines]
    buckets = {(benefit.get("oop_id"), benefit.get("oop_remaining_cents")) for benefit in terms}
    known = {(key, cap) for key, cap in buckets if key and type(cap) is int and cap > 0}
    if len(known) != 1 or any((key, cap) not in known and (key or cap is not None) for key, cap in buckets):
        return []
    _, cap = next(iter(known))
    # A procedure-specific independently supported component can fund a
    # visit advance while another service remains unpriced.
    floors = [_projection(line, rule, shared=True) if proof else None
              for line, rule, proof in zip(lines, line_rules, individual)]
    shared = [index for index, benefit in enumerate(terms) if (benefit.get("copay_cents") or 0) > 0
              and str(benefit.get("copay_period") or "").upper() in _VISIT_PERIODS]
    candidates = []
    for index, line in enumerate(lines):
        if index not in shared and floors[index] and floors[index]["minimum_cents"] > 0:
            component = _scenario([line], floors[index]["minimum_cents"], individual[index]["maximum_cents"],
                                  [floors[index], individual[index]])
            independently_covered = terms[index].get("service_coverage_confirmed") is True
            if independently_covered:
                component["independently_covered"] = True
            if len(buckets) == 1 or independently_covered:
                candidates.append(component)
    if len(buckets) != 1 or not all(floors):
        return candidates
    if shared:
        without_copays = {index: _projection(lines[index], line_rules[index], shared=True, omit_copay=True)
                          for index in shared}
        if not all(without_copays.values()):
            return []
        base = sum((without_copays.get(index) or floor)["minimum_cents"] for index, floor in enumerate(floors))
        # One visit/day copay is counted, at the least expensive applicable
        # allocation. Independently chargeable procedure copays are retained.
        minimum = base + min(floors[index]["minimum_cents"] - without_copays[index]["minimum_cents"] for index in shared)
    else:
        minimum = sum(floor["minimum_cents"] for floor in floors)
    minimum = min(cap, minimum)
    if minimum > 0:
        candidates.append(_scenario(lines, minimum, min(cap, sum(proof["maximum_cents"] for proof in individual)), individual))
    return candidates


def attach_line_proofs(line, rate, rules, prior_lines, codes, rates, payload, service_date):
    """Preserve local calculation rules until the encounter alternatives run."""
    terms = line["benefits"]
    rated_line = {**line, "rate_id": rate.get("id")}
    line["_arrival_scenario_rules"] = {key: rules[key] for key in ("cost_share", "cost_share_sequence") if key in rules}
    line["_arrival_scenario_rate"] = rate.get("id")
    if not prior_lines and line["calculation"] is None:
        if outcome := prebooking_invariants.collection_outcomes(terms, rated_line, rules):
            line["arrival_cost_share_range"] = outcome
    if floor := prebooking_percentage_floor.percentage_line_floor(terms, rated_line, rules,
            prebooking_invariants.encounter_upper(codes, rates)):
        line["arrival_percentage_floor"] = floor
    if len(codes) == 1 and payload is not None:
        if office := prebooking_invariants.office_scope_floor(terms, rated_line, payload, service_date, rules):
            line["arrival_office_scope_floor"] = office


def record_alternatives(price: dict, rules: dict) -> None:
    lines = price["lines"]
    if not price["complete"] or any(line.get("allowed_basis") not in prebooking_invariants._EXACT_RATE_BASES
                                    for line in lines):
        rated_lines = [{**line, "rate_id": line.get("_arrival_scenario_rate")} for line in lines]
        price["_arrival_scenarios"] = alternatives({**price, "lines": rated_lines}, rules)
        if not price.get("service_issues") and not price.get("conditional"):
            price["_payer_answer_scope"] = prebooking_verified_answers.scope(rated_lines)
    for line in lines:
        line.pop("_arrival_scenario_rules", None)
        line.pop("_arrival_scenario_rate", None)


def collection_amount(scenario: dict, selected: list[dict]) -> dict | None:
    scope = set(scenario["service_ids"])
    items = [{"code": row["code"], "units": row["units"]} for row in selected if row.get("id") in scope]
    if len(items) != len(scope):
        return None
    source = "the applicable fee" if scenario["basis"] == "contracted" else "an approved pricing reference"
    scope_description = " for the listed covered services" if scenario.get("partial_service_coverage") else ""
    return {"amount_cents": scenario["amount_cents"], "basis": "refundable_reference_advance",
            "components": None, "reason": f"Collect a refundable advance{scope_description} based on {source} and the lowest supported member share. "
            "Apply it to the processed claim and refund any excess. The final patient balance is open.",
            "scenario": {"services": items, "rate_basis": scenario["basis"],
                         "minimum_cents": scenario["minimum_cents"], "maximum_cents": scenario["maximum_cents"]}}


def project_fixed_office_reference(estimate: dict) -> None:
    """Complete the office estimate from an approved fee and a supported fixed copay."""
    from app.insurance.prebooking_reference_pricing import total_for_verified_coverage

    scope = estimate.get("_pricing_scope") or {}
    benefits, rows = scope.get("benefits") or {}, scope.get("priced_rows") or {}
    lines, collection = estimate.get("lines") or [], estimate.get("collection") or {}
    amount = collection.get("amount_cents")
    if (estimate.get("patient_min_cents") is not None or set(estimate.get("financial_gaps") or []) != {"clinic_rate"}
            or collection.get("basis") != "office_copay" or type(amount) is not int or amount <= 0
            or estimate.get("collection_blocker") or len(lines) != 1 or len(rows) != 1
            or estimate.get("network_status") != "in_network" or lines[0].get("role") != "visit"
            or not identity.patient_benefits_bound(scope.get("comparison"))
            or not network_participation.verified_in_network(benefits)
            or any(estimate.get(key) for key in ("qmb_protected", "cost_share_protected", "original_medicare"))
            or any(benefits.get(key) for key in ("has_secondary", "reported_secondary_payer", "resolved_secondary"))):
        return
    row_id, row = next(iter(rows.items()))
    terms = row.get("benefits") or {}
    line = lines[0]
    copay, remaining, fee = terms.get("copay_cents"), terms.get("oop_remaining_cents"), estimate.get("allowed_total_cents")
    if (set((scope.get("review") or {}).get("selected_ids") or []) != {row_id}
            or row.get("code") != line.get("code") or row.get("units") != 1 or line.get("units") != 1
            or row.get("modifiers") or row.get("conditions") or row.get("allowed_cents") != line.get("allowed_cents")
            or type(fee) is not int or line.get("allowed_cents") != fee
            or total_for_verified_coverage([row], rows, benefits, True) != fee
            or terms.get("active") is not True or terms.get("deductible_applies") is not False
                and terms.get("deductible_remaining_cents") != 0
            or str(terms.get("coinsurance_percent")) not in {"0", "0.0", "0.00"}
            or type(copay) is not int or type(remaining) is not int or not 0 < amount <= copay <= min(fee, remaining)
            or any(terms.get(key) for key in ("source_errors", "oop_remaining_conflict_ids", "unresolved_limit_ids",
                "diagnosis_unverified_ids", "separate_copay_limit", "has_secondary", "reported_secondary_payer"))):
        return
    estimate.update(estimate_status="conditional", patient_min_cents=copay, patient_max_cents=copay,
                    plan_total_cents=None, financial_gaps=[])
    line["patient_cents"] = copay


def diagnostic_cap(terms: dict, copay: int) -> tuple[int, int | None] | None:
    from app.insurance.prebooking_evidence import nonbinding_family_bound
    if nonbinding_family_bound(terms, "oop", copay) is not None:
        levels = terms["accumulator_evidence"]["oop"]["in_network"]
        return levels["individual"]["remaining_cents"], levels["family"]["remaining_cents"]
    balance = terms.get("oop_remaining_cents")
    if (terms.get("oop_balance_scope") not in {"conflict", "family_fallback", "family_rule_unverified"}
            and not terms.get("oop_remaining_conflict_ids") and type(balance) is int and balance >= copay):
        return balance, None
    return None


def project_fixed_diagnostic_reference(estimate: dict) -> None:
    """Recognize one daily diagnostic copay across a verified set of services."""
    from app.insurance import cpt_rules
    from app.insurance.prebooking_reference_pricing import total_for_verified_coverage

    scope = estimate.get("_pricing_scope") or {}
    benefits, rows = scope.get("benefits") or {}, scope.get("priced_rows") or {}
    lines, collection = estimate.get("lines") or [], estimate.get("collection") or {}
    amount, fee = collection.get("amount_cents"), estimate.get("allowed_total_cents")
    already_priced = estimate.get("patient_min_cents") == estimate.get("patient_max_cents") == amount
    if (not (already_priced and not estimate.get("financial_gaps") or estimate.get("patient_min_cents") is None
             and set(estimate.get("financial_gaps") or []) == {"out_of_pocket"})
            or collection.get("basis") != "diagnostic_day_copay" or type(amount) is not int or type(fee) is not int
            or not 0 < amount <= fee or not lines or len(lines) != len(rows) or estimate.get("collection_blocker")
            or estimate.get("network_status") != "in_network" or not identity.patient_benefits_bound(scope.get("comparison"))
            or not network_participation.verified_in_network(benefits)
            or any(estimate.get(key) for key in ("deposit_protected", "qmb_protected", "cost_share_protected", "original_medicare"))
            or any(benefits.get(key) for key in ("has_secondary", "reported_secondary_payer", "resolved_secondary"))):
        return
    if (set((scope.get("review") or {}).get("selected_ids") or []) != set(rows)
            or total_for_verified_coverage(list(rows.values()), rows, benefits, True) != fee):
        return
    # The calculator has already bound a positive diagnostic copay. For a
    # bundle, independently verify that every line shares the same daily
    # payer row, the same applicable balances and no additional cost sharing.
    displayed = {line["code"]: line for line in lines}
    if len(displayed) != len(rows) or set(displayed) != {row["code"] for row in rows.values()}:
        return
    balances = set()
    sources = set()
    for row in rows.values():
        line, terms = displayed[row["code"]], row.get("benefits") or {}
        if (row["code"] not in cpt_rules.NCS_CODES | cpt_rules.EMG_ADD_ONS
                or row.get("units") != 1 or line.get("units") != 1 or row.get("modifiers") or row.get("conditions")
                or row.get("allowed_cents") != line.get("allowed_cents") or row["allowed_cents"] <= 0
                or terms.get("active") is not True or terms.get("copay_cents") != amount
                or terms.get("network_status") != "in_network" or terms.get("service_coverage_confirmed") is False
                or terms.get("deductible_applies") is True and terms.get("deductible_remaining_cents") != 0
                or terms.get("deductible_applies") is not False and terms.get("deductible_applicability") != "DOES_NOT_APPLY"
                    and terms.get("deductible_remaining_cents") != 0
                or str(terms.get("coinsurance_percent")) not in {"0", "0.0", "0.00"}
                or not diagnostic_cap(terms, amount)
                or terms.get("cost_share") in {"coinsurance", "cumulative"}
                or any(terms.get(key) for key in ("source_errors", "oop_remaining_conflict_ids", "unresolved_limit_ids",
                    "diagnosis_unverified_ids", "separate_copay_limit", "has_secondary", "reported_secondary_payer",
                    "coverage_status_conflict", "coverage_dates_invalid", "historical_only", "excluded_service_evidence_ids"))
                or terms.get("service_date_matches") is False):
            return
        if len(rows) > 1 and (not terms.get("copay_id") or terms.get("copay_period") not in _VISIT_PERIODS
                or terms.get("service_coverage_confirmed") is not True):
            return
        sources.add((terms.get("copay_id"), terms.get("copay_period")))
        balances.add(diagnostic_cap(terms, amount))
    if len(sources) != 1 or len(balances) != 1:
        return
    scope["fixed_diagnostic_day_copay"] = amount
    if already_priced:
        return
    individual, family = next(iter(balances))
    note = ("The confirmed remaining out-of-pocket balance supports the diagnostic copay." if family is None else
            f"The reported individual out-of-pocket remaining ${individual / 100:,.2f} and family remaining "
            f"${family / 100:,.2f} both cover the copay; either household rule supports the diagnostic copay.")
    def relevant(issue: str) -> bool:
        return not (issue.startswith("Separate medical and supplementary coverage was returned; unassigned out-of-pocket")
                    or issue.startswith("The insurer did not return enough applicable benefit terms")
                    or issue == "Resolve the preceding service before allocating the remaining visit balances.")
    estimate.update(estimate_status="conditional", patient_min_cents=amount, patient_max_cents=amount,
                    financial_gaps=[], plan_total_cents=None,
                    issues=[issue for issue in estimate.get("issues") or [] if relevant(issue)] + [note])
    for line in lines:
        # A shared copay is a visit charge, with no arbitrary allocation to one CPT.
        line.update(patient_cents=amount if len(lines) == 1 else None,
                    issues=[issue for issue in line.get("issues") or [] if relevant(issue)])
    collection["reason"] = "Collect the applicable diagnostic copay once. The remaining out-of-pocket balance supports this amount."


def project_conditional_range(estimate: dict) -> None:
    """Expose a whole selected-service model without turning it into liability."""
    project_fixed_office_reference(estimate)
    project_fixed_diagnostic_reference(estimate)
    scope = estimate.get("_pricing_scope") or {}
    benefits, lines = scope.get("benefits") or {}, estimate.get("lines") or []
    candidates = scope.get("arrival_scenarios") or []
    if (estimate.get("patient_min_cents") is not None or (estimate.get("collection") or {}).get("amount_cents") is not None
            or len(lines) != 1 or len(candidates) != 1
            or estimate.get("collection_blocker") or estimate.get("network_status") != "in_network"
            or not identity.patient_benefits_bound(scope.get("comparison") or {})
            or not network_participation.verified_in_network(benefits) or benefits.get("active") is not True
            or any(estimate.get(key) for key in ("deposit_protected", "qmb_protected", "cost_share_protected", "original_medicare"))
            or set(estimate.get("financial_gaps") or []) - {"deductible", "out_of_pocket", "clinic_rate", "calculation_evidence", "cost_sharing"}):
        return
    candidate = candidates[0]
    low, high = candidate.get("minimum_cents"), candidate.get("maximum_cents")
    allowed = lines[0].get("allowed_cents")
    if not all(type(value) is int for value in (low, high, allowed)) or not 0 < low <= high <= allowed:
        return
    estimate.update(estimate_status="conditional", patient_min_cents=low, patient_max_cents=high,
                    allowed_total_cents=allowed, plan_total_cents=None)
    lines[0].update(modeled_patient_min_cents=low, modeled_patient_max_cents=high)
    if candidate.get("basis") == "reference" and "clinic_rate" not in estimate["financial_gaps"]:
        estimate["financial_gaps"].append("clinic_rate")
