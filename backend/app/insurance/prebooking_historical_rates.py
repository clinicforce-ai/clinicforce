"""Use recent adjudicated allowances only at an independently matched visit scope."""
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from app.core import prebooking_identity_store
from app.insurance import identity, network_participation, payer_allowance, prebooking_ecw


def _day(value):
    try:
        if len(value) == 8:
            value = f"{value[:4]}-{value[4:6]}-{value[6:]}"
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _prior_scope(row, context, policy, current_product, payer):
    visit, review = row.get("visit") or {}, row.get("review") or {}
    source, inputs, result = (visit.get(key) or {} for key in ("source", "inputs", "result"))
    benefits = result.get("benefits") or {}
    plan = (result.get("plan_details") or {}).get("stedi") or benefits.get("plan_details") or {}
    if (visit.get("payer_id") != payer["stediId"] or source.get("_patient_id") != (policy.get("source") or {}).get("_patient_id")
            or not identity.patient_benefits_bound(benefits.get("identity") or result.get("identity") or {})
            or not network_participation.verified_in_network(benefits)
            or payer_allowance.product_binding(plan) != current_product
            or (source.get("billing_provider") or {}).get("npi") != context["billing_npi"]
            or (inputs.get("rendering_provider") or source.get("rendering_provider") or {}).get("npi") != context["rendering_npi"]
            or source.get("location_id") != context["location_id"] or inputs.get("place_of_service") != context["place_of_service"]):
        return []
    return [{**line, "units": (review.get("confirmed_units") or {}).get(line["id"], line.get("units"))}
            for line in result.get("codes") or [] if line.get("id") in (review.get("selected_ids") or [])]


def scoped_references(practice, details, policy, payer, product, context, lines, day, remittances):
    """Require exact patient, medical product, billing/rendering provider, POS and CPT.

    Prior payment is estimation evidence. Never use a historical patient share
    or accumulator as the current patient's benefit or contracted allowance.
    """
    visit_day = _day(day)
    product_key = payer_allowance.product_binding(product)
    if (not visit_day or not product_key or not product.get("names") or not (product.get("group_number") or product.get("plan_number"))
            or not (policy.get("source") or {}).get("_patient_id")
            or not all(context.get(key) for key in ("billing_npi", "rendering_npi", "location_id", "place_of_service"))):
        return []
    member = identity.normalized(details.get("member_id"))
    if not member or not details.get("birth_date"):
        return []
    candidates = {}
    selected_codes = {line["code"] for line in lines}
    for remit in remittances:
        if remit.get("code") not in selected_codes:
            continue
        prior_day = _day(remit.get("service_date"))
        if (not prior_day or not visit_day - timedelta(days=90) <= prior_day < visit_day
                or prior_day.year != visit_day.year or remit.get("claim_status") != "1"
                or not prebooking_ecw.matches_payer(remit.get("payer") or "", payer)
                or remit.get("place_of_service") != context["place_of_service"]):
            continue
        allowed, paid, responsibility = (remit.get(key) for key in
                                         ("allowed_cents", "insurer_paid_cents", "patient_responsibility_cents"))
        if (not all(type(value) is int and value >= 0 for value in (allowed, paid, responsibility))
                or not 0 < allowed <= 100_000_000 or allowed != paid + responsibility):
            continue
        try:
            units = Decimal(str(remit["paid_units"]))
            if not units.is_finite() or units <= 0 or units != units.to_integral_value() or allowed % int(units):
                continue
        except (InvalidOperation, TypeError, ValueError, KeyError):
            continue
        candidates.setdefault(prior_day, []).append((remit, allowed // int(units), int(units)))
    results = {}
    for old_day in sorted(candidates, reverse=True)[:12]:
        rows = prebooking_identity_store.financial_cases(practice, member, details["birth_date"], old_day.isoformat())
        scopes = [scoped for row in rows if (scoped := _prior_scope(row, context, policy, product_key, payer))]
        if len(scopes) != 1:
            continue
        for selected in lines:
            if selected["id"] in results:
                continue
            code, modifiers = selected["code"], selected.get("modifiers") or []
            comparisons = [value for remit, value, units in candidates[old_day]
                           if remit.get("code") == code and remit.get("modifiers") == modifiers and units == selected["units"]
                           and sum(prior.get("code") == code and (prior.get("modifiers") or []) == modifiers
                                   and prior.get("units") == units for prior in scopes[0]) == 1]
            if len(comparisons) == 1:
                results[selected["id"]] = {"id": selected["id"], "code": code, "modifiers": modifiers,
                    "units": selected["units"], "unit_allowed_cents": comparisons[0],
                    "source": f"Matched prior adjudicated allowance ({old_day.isoformat()})",
                    "product_binding": product_key}
    return list(results.values())
