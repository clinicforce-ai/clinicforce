"""Scope independent financial calculations to the selected visit components."""
from psycopg import Error as DatabaseError
from app.insurance import cpt_rules, prebooking_collection, visit_estimate
from app.insurance import prebooking_combined_copay as combined_copay


def apply_independent_office_component(estimate: dict, practice_id: str, details: dict, context: dict | None,
                                       payer: dict, provider: dict, payload: dict, service_date: str,
                                       lines: list[dict], *, provisional: bool, unresolved: set[str] | None = None) -> None:
    """Reuse standalone benefit decisions for separately selected services."""
    from app.api.routers.staff_flow.staff_prebooking_pricing import _estimate_from_payer
    estimate.pop("_independent_office", None)
    office = [line for line in lines if visit_estimate.clinical_group(line["code"]) == "visit"]
    reason = details.get("reason") or ""
    separate_office = len(office) == 1 and (office[0]["code"] in cpt_rules.planned_cpt_codes(reason)
                                           or cpt_rules.separate_office_requested(reason))
    if separate_office and cpt_rules.diagnostic_scenario(lines) and context and estimate.get("_pricing_scope"):
        if payload.get("_prebooking_retained_scope_conflicts") or payload.get("_prebooking_additional_financial_conflict"):
            return
        def calculate(selected):
            # The single encounter payment is deducted after combining the components.
            review = {**estimate["_pricing_scope"]["review"]}
            review.pop("payments", None)
            return _estimate_from_payer(practice_id, details, context, payer, provider, payload, service_date,
                                        selected, component_review=review)
        try:
            if combined_copay.project(estimate, lines, office[0], calculate, details, unresolved or set(), provider):
                return
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError, DatabaseError):
            return
    if (not context or not estimate.get("_pricing_scope") or len(lines) <= 1 or len(office) != 1
            or office[0].get("units") != 1 or office[0].get("modifiers")
            or (estimate.get("collection") or {}).get("amount_cents") is not None
            or "98" in (unresolved or set()) or (provisional and not separate_office) or estimate.get("deposit_protected") or details.get("collection_blocker")
            or estimate.get("qmb_protected") or estimate.get("cost_share_protected")
            or estimate.get("collection_blocker") not in (None, "ClinicForce could not establish coverage for every planned service.",
                prebooking_collection.POTENTIAL_OOP_ZERO_BLOCKER, prebooking_collection.UNRESOLVED_SERVICE_LIMIT_BLOCKER)
            or set(estimate.get("financial_gaps") or []) & {"billing_protection", "secondary_coverage", "provider_network", "network_tier"}):
        return
    scoped = estimate.get("_pricing_scope") or {}
    try:
        component = _estimate_from_payer(practice_id, details, context, payer, provider, payload, service_date,
                                         office, component_review=scoped.get("review"))
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError, DatabaseError):
        return
    if component.get("network_status") == "out_of_network" and not component.get("collection_blocker"):
        estimate["_independent_office"] = component
    collection = component["collection"]
    if (collection.get("basis") == "office_copay" and type(collection.get("amount_cents")) is int
            and collection["amount_cents"] > 0 and not component.get("collection_blocker")
            and not (provisional and component.get("network_status") != "in_network")):
        estimate["collection"] = {**collection, "basis": "independent_component",
            "reason": "Collect only the supported office-visit copay. Other planned service responsibility remains unresolved."}
        if provisional:
            estimate["collection"]["_provisional_office_copay"] = True
