"""Verify an explicitly named employer-group primary alongside the scoped HETS reply."""
from __future__ import annotations

from psycopg import Error as DatabaseError

from app.insurance import (commercial, identity, insurance_product, network_participation, network_product_roster,
                           prebooking, prebooking_ecw, prebooking_recovery, prebooking_requirements,
                           prebooking_runtime)
from app.insurance.stedi_benefits.payer_order import reported_medicare_part_b_secondary, reported_secondary_payer


def _verified_network(payload: dict, benefits: dict, scope: dict, route: dict, product: str, context: dict,
                      day: str, *, practice_id: str | None) -> str:
    if network_participation.verified_out_of_network(benefits):
        return "out_of_network"
    if network_participation.verified_in_network(benefits):
        return "in_network"
    if not practice_id:
        return "unknown"
    source = {"payer_plan_names": [product], "payer_plan_bound": True, "payer_network_names": [],
              "rendering_provider": {"npi": context["rendering_npi"]}, "location_id": context.get("location_id"),
              "billing_provider": {"npi": context.get("billing_npi")}}
    inputs = {"rendering_provider": source["rendering_provider"], "service_date": day,
              "place_of_service": context.get("place_of_service")}
    benefits["identity"] = identity.compare(payload, {
        "patient_first": scope["given_name"], "patient_last": scope["family_name"],
        "patient_birth_date": scope["birth_date"], "member_id": scope["member_id"],
        "subscriber_first": scope.get("subscriber_given_name") or scope["given_name"],
        "subscriber_last": scope.get("subscriber_family_name") or scope["family_name"],
        "relationship": "" if scope.get("relationship") == "dependent" else "self",
        "payer_id": route["stediId"],
    })
    result: dict = {}
    try:
        network_product_roster.apply(result, benefits, practice_id, route["displayName"], inputs, source, payload)
    except (DatabaseError, RuntimeError, ValueError):
        return "unknown"
    if ((result.get("network_evidence") or {}).get("match_kind") == "exact_product"
            and network_participation.verified_in_network(benefits)):
        return "in_network"
    return "unknown"


async def verify(client, details: dict, cms_payer: dict, msp: dict, ecw_policy: dict, context: dict,
                 day: str, inquiry_date: str | None, check_ids: list[str], *, allow_discovery: bool,
                 practice_id: str | None) -> None:
    """Enrich staff scheduling evidence, leaving residual liability to the claim."""
    from app.insurance.prebooking_medicare import named_private_route, private_member_scope
    from app.insurance.prebooking_payer_call import _benefits_contact, payer_phone

    name, npi = msp.get("primary_payer"), context.get("rendering_npi")
    if not name or not npi or not msp.get("dated_employer_group"):
        return
    route = await named_private_route(client, name)
    if not route or prebooking_recovery.unsupported(route):
        return
    if not msp.get("phone") and (phone := payer_phone(route)):
        msp.update(phone=phone, phone_source="Stedi payer directory")
    match = await private_member_scope(client, details, cms_payer, route, name, ecw_policy, npi, day,
                                       allow_discovery=allow_discovery, practice_id=practice_id, self_only=False,
                                       policy_number=msp.get("policy_number"))
    if not match:
        return
    scope, _ = match
    provider, reply = await prebooking_runtime.required("stedi_eligibility", lambda: prebooking_recovery.general_check(
        client, scope, route, npi, context.get("billing_npi"), client.settings.api_key, inquiry_date, check_ids),
        medicare_secondary=True)
    payload = prebooking_recovery.payload_of(reply)
    if (reply.get("outcome") != "complete" or not prebooking_requirements.same_payer(payload, route)
            or not prebooking.matches_identity(payload, scope) or (payload.get("provider") or {}).get("npi") != npi
            or commercial.eligibility_errors(payload) or prebooking_recovery.warning_actions(payload)
            or prebooking.evaluate(payload, scope, day)["status"] != "active_today"
            or not provider or inquiry_date and not prebooking.confirmed_service_category(
                payload, "30", day, [], provider, context, explicit_date=True)):
        return
    names = commercial.plan_details(payload).get("names") or []
    if (len(names) != 1 or identity.generic_plan_label(names[0])
            or insurance_product.classify(names) != "commercial"
            or any(label in names[0].casefold() for label in ("medicare supplement", "medigap", "medicare part"))):
        return
    benefits = commercial.normalize_stedi_271(payload, "30", False, service_date=day,
                                            provider_npi=npi, place_of_service=context.get("place_of_service"))
    if (benefits.get("coverage_status_conflict") or benefits.get("coverage_dates_invalid")
            or benefits.get("service_date_matches") is False):
        return
    secondary = reported_secondary_payer(payload, day) or {}
    msp.update(primary_plan_name=names[0], primary_network_status=_verified_network(
        payload, benefits, scope, route, names[0], context, day, practice_id=practice_id),
        primary_order_corroborated=bool(reported_medicare_part_b_secondary(payload, day)
            and prebooking_ecw.matches_payer(secondary.get("payer") or "", cms_payer)))
    if contact := _benefits_contact(payload, day):
        msp.update(phone=contact[1], phone_source="Stedi 271 benefits contact")
