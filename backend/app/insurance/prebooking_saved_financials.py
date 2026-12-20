"""Reuse verified booked-visit records when the prospective visit has the same scope."""
from __future__ import annotations

from app.core import prebooking_identity_store
from app.insurance import identity


def _line_scope(line: dict) -> tuple:
    return line.get("code"), tuple(line.get("modifiers") or ()), line.get("units")


def review(practice_id: str, details: dict, context: dict, payer_id: str, service_date: str,
           lines: list[dict], patient_binding: str, product_binding: str) -> dict:
    member = identity.normalized(details.get("member_id"))
    if not all((member, details.get("birth_date"), context.get("rendering_npi"),
                context.get("billing_npi"), context.get("location_id"), context.get("place_of_service"),
                patient_binding, product_binding)):
        return {}
    rows = prebooking_identity_store.financial_cases(practice_id, member, details["birth_date"], service_date)
    matches = []
    for row in rows:
        case = row["visit"]
        booked, prior = case.get("inputs") or {}, row["review"]
        result = case.get("result") or {}
        source = case.get("source") or {}
        if (not isinstance(prior, dict) or case.get("payer_id") != payer_id or
                ((result.get("benefits") or {}).get("identity") or result.get("identity") or {}).get("binding") != patient_binding
                or source.get("location_id") != context["location_id"]
                or (booked.get("rendering_provider") or source.get("rendering_provider") or {}).get("npi") != context["rendering_npi"]
                or (source.get("billing_provider") or {}).get("npi") != context["billing_npi"]
                or booked.get("place_of_service") != context["place_of_service"]):
            continue
        selected_ids = prior.get("selected_ids") or []
        selected = [{**line, "units": (prior.get("confirmed_units") or {}).get(line["id"], line.get("units"))}
                    for line in result.get("codes") or [] if line.get("id") in selected_ids]
        if len(selected) != len(lines) or {_line_scope(row) for row in selected} != {_line_scope(row) for row in lines}:
            continue
        prior_ids = {_line_scope(line): line["id"] for line in selected}
        matches.append((prior, prior_ids, source.get("appointment_id") or booked.get("appointment_id"), result, source))
    if len(matches) != 1:
        return {}
    prior, prior_ids, appointment_id, result, source = matches[0]
    exact_visit = bool(details.get("appointment_id")) and appointment_id == details["appointment_id"]
    answer: dict = {"payer_allowances": {}, "lines": {}}
    if exact_visit:
        from app.insurance.ecw_billing import collection_note
        note = collection_note(source.get("appointment_fields") or []) or result.get("billing_note") or {}
        if note.get("kind") in {"no_collection", "self_pay"}:
            answer["billing_note"] = {"kind": note["kind"]}
        for key, adverse in (("card_check", {"conflict", "mismatch", "multiple_cards"}),
                             ("coordination", {"primacy_reported", "primacy_conflict"})):
            evidence = result.get(key) or {}
            if evidence.get("status") in adverse:
                answer[key] = {"status": evidence["status"]}
    for line in lines:
        old_id = prior_ids[_line_scope(line)]
        allowance = (prior.get("payer_allowances") or {}).get(old_id) or {}
        if allowance.get("product_binding") == product_binding and allowance.get("patient_binding") == patient_binding:
            answer["payer_allowances"][line["id"]] = dict(allowance)
            if not exact_visit:
                answer["payer_allowances"][line["id"]].pop("balance_billing", None)
        if exact_visit:
            verification = (prior.get("lines") or {}).get(old_id) or {}
            answer["lines"][line["id"]] = {key: verification[key] for key in ("authorization", "referral")
                if key in verification}
    payments = prior.get("payments") or {}
    if (exact_visit and type(payments.get("amount_cents")) is int and payments["amount_cents"] >= 0
            and all(payments.get(key) for key in ("reference", "actor_id", "verified_at"))):
        answer["payments"] = payments
    clearance = prior.get("billing_protection") or {}
    if all(clearance.get(key) for key in ("reference", "actor_id", "verified_at")) and (
            clearance.get("patient_binding", clearance.get("identity_binding")) == patient_binding
            and clearance.get("product_binding") == product_binding and clearance.get("payer_id") == payer_id
            and clearance.get("service_date") == service_date and clearance.get("status") in {"qmb", "not_qmb"}):
        answer["billing_protection"] = clearance
    return answer


def collection_hold(review: dict) -> str | None:
    """Respect a verified billing instruction or conflict for this exact visit."""
    kind = (review.get("billing_note") or {}).get("kind")
    if kind == "no_collection":
        return "The verified eCW billing instruction for this visit says to collect nothing upfront."
    if kind == "self_pay":
        return "The verified eCW billing instruction directs self-pay. Confirm the patient's self-pay election before charging."
    if (review.get("card_check") or {}).get("status") in {"conflict", "mismatch", "multiple_cards"}:
        return "Current insurance details conflict with the verified visit record. Resolve the insurance card before collecting."
    if (review.get("coordination") or {}).get("status") in {"primacy_reported", "primacy_conflict"}:
        return "Payer order in the verified visit record is unresolved. Confirm coordination before collecting."
    return None
