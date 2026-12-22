"""Bind Medicare plan routing and scheduling to evidence for the same visit."""
from __future__ import annotations

import re

import httpx

from app.insurance import (commercial, identity, insurance_product, prebooking, prebooking_ecw, prebooking_hets,
                           prebooking_recovery, prebooking_requirements, prebooking_runtime, stedi_payers, network_participation)
from app.insurance.stedi_benefits.payer_order import reported_medicare_part_b_secondary

_POLICY_FIELDS = ("member_id", "given_name", "family_name", "relationship", "subscriber_given_name",
                  "subscriber_family_name", "subscriber_birth_date")
_MA_PLAN_TYPES = {"medicare_advantage_dsnp": "D-SNP", "medicare_advantage_group_ppo": "Group PPO",
                  "medicare_advantage_regional_ppo": "Regional PPO", "medicare_advantage_local_ppo": "Local PPO",
                  "medicare_advantage_hmo": "HMO"}


async def named_private_route(client, name: str) -> dict | None:
    """Resolve the exact payer named by HETS through the Stedi directory."""
    try:
        route = await stedi_payers.search_payer(name, [], client.settings.api_key, transport=client.transport)
    except (httpx.HTTPError, ValueError, TypeError):
        return None
    if route and prebooking_ecw.matches_payer(name, route) and not stedi_payers.original_medicare_route(route):
        return route
    return None


async def private_member_scope(client, details: dict, cms_payer: dict, route: dict, name: str,
                               ecw_policy: dict, npi: str, day: str, *, allow_discovery: bool,
                               practice_id: str | None, self_only: bool,
                               policy_number: str | None = None) -> tuple[dict, dict | None] | None:
    """Bind a distinct policy to the names and date of birth from the CMS inquiry."""
    policies = [candidate for candidate in ecw_policy.get("other_policies") or []
                if candidate.get("member_id") and (not self_only or candidate.get("relationship") == "self")
                and prebooking_ecw.matches_payer(candidate.get("insurer_text") or "", route)]
    if not policies and practice_id:
        chart = await prebooking_runtime.required("read_ecw_policy", lambda: prebooking_ecw.replacement_policy(
            practice_id, details, route, day))
        if chart and chart.get("multiple") and not chart.get("member_id"):
            return None
        if chart and chart.get("member_id") and (not self_only or chart.get("relationship") == "self"):
            policies = [chart]
    policy = None
    if len(policies) == 1:
        policy = policies[0]
        scope = {**details, **{key: policy.get(key) for key in _POLICY_FIELDS}}
        if any(identity.normalized(scope.get(key)) != identity.normalized(details.get(key))
               for key in ("given_name", "family_name")):
            return None
    elif not policies and allow_discovery:
        found = await prebooking_runtime.required("insurance_discovery", lambda: prebooking_recovery.discover(
            details, npi, client.settings.api_key, day, cms_payer, replacement=True,
            named_payer=name, transport=client.transport))
        if not found or found[1]["stediId"] != route["stediId"]:
            return None
        scope = found[0]
    else:
        return None
    member = identity.normalized(scope.get("member_id"))
    if (prebooking_requirements.missing(scope, route) or member == identity.normalized(details["member_id"])
            or policy_number and member != identity.normalized(policy_number)):
        return None
    return scope, policy


async def _private_medical_route(client, details: dict, cms_payer: dict, enrollment: dict,
                                ecw_policy: dict, context: dict, day: str, inquiry_date: str | None,
                                check_ids: list[str], *, allow_discovery: bool, practice_id: str | None) -> tuple | None:
    name, npi = enrollment.get("insurer"), context.get("rendering_npi")
    if not name or not npi or enrollment.get("conflicting"):
        return None
    route = await named_private_route(client, name)
    if not route:
        return None
    from app.insurance.prebooking_payer_call import payer_phone
    if not enrollment.get("phone") and (phone := payer_phone(route)):
        enrollment.update(phone=phone, phone_source="Stedi payer directory")
    if prebooking_recovery.unsupported(route):
        return None
    match = await private_member_scope(client, details, cms_payer, route, name, ecw_policy, npi, day,
                                       allow_discovery=allow_discovery, practice_id=practice_id, self_only=True)
    if not match:
        return None
    scope, policy = match
    api_key = client.settings.api_key
    provider, reply = await prebooking_runtime.required("stedi_eligibility", lambda: prebooking_recovery.general_check(
        client, scope, route, npi, context.get("billing_npi"), api_key, inquiry_date, check_ids), medicare_advantage=True)
    payload = prebooking_recovery.payload_of(reply)
    product = commercial.plan_details(payload)
    names = product.get("names") or []
    returned_plan = ((payload.get("subscriber") or {}).get("additionalInformation") or {}).get("plan") or {}
    plan_name = identity.normalized(enrollment.get("plan_name"))
    exact_name = bool(plan_name and len(names) == 1 and identity.normalized(names[0]) == plan_name)
    reported_number = identity.normalized(returned_plan.get("number"))
    contract = identity.normalized(enrollment.get("contract_number"))
    number = identity.normalized(enrollment.get("plan_number"))
    exact_id = bool(contract and number and reported_number == contract + number)
    conflicting_id = bool(contract and number and re.fullmatch(r"[a-z][0-9]{7}", reported_number)
                          and not exact_id)
    if (reply.get("outcome") != "complete" or not prebooking_requirements.same_payer(payload, route)
            or (payload.get("provider") or {}).get("npi") != npi
            or not prebooking.matches_identity(payload, scope) or commercial.eligibility_errors(payload)
            or prebooking.evaluate(payload, scope, day)["status"] != "active_today"
            or conflicting_id or not (exact_name or exact_id or insurance_product.is_medicare_advantage(names))):
        return None
    if policy:
        others = [candidate for candidate in ecw_policy.get("other_policies") or []
                  if candidate is not policy and not (prebooking_ecw.matches_payer(
                      candidate.get("insurer_text") or "", cms_payer)
                      and identity.normalized(candidate.get("member_id")) == identity.normalized(details["member_id"]))]
        policy = {**policy, "other_policies": others, "multiple": bool(others)}
        scope = {**scope, "ecw_multiple_policies": bool(others)}
        scope.pop("_prebooking_ecw_policy", None)
        prebooking_ecw.update_policy_multiplicity(scope, policy)
    return scope, route, provider, reply, policy


async def research(client, details: dict, payer: dict, provider: dict, response: dict,
                   context: dict | None, ecw_policy: dict | None, service_date: str, inquiry_date: str | None,
                   check_ids: list[str], *, allow_discovery: bool, practice_id: str | None) -> tuple:
    scheduling = {}
    payload = prebooking_recovery.payload_of(response)
    if response.get("outcome") != "complete" or not provider.get("npi"):
        return details, payer, provider, response, scheduling, ecw_policy
    if stedi_payers.original_medicare_route(payer):
        scheduling = prebooking_hets.enrollment(payload, details, payer, provider["npi"], service_date,
                                               current_inquiry=inquiry_date is None)
        # An exact HETS reply establishes identity independently of a linked
        # chart. If the initial chart lookup found nothing, investigate any
        # other current policies using the verified demographics before pricing.
        # Unavailable eCW does not invalidate an independently bound HETS reply.
        bound = prebooking.fill_payer_name(payload, details)
        if (practice_id and not ecw_policy and not scheduling.get("medicare_advantage")
                and stedi_payers.active_part_b_271(payload, service_date)
                and prebooking_requirements.same_payer(payload, payer)
                and str((payload.get("provider") or {}).get("npi") or "") == provider["npi"]
                and all(bound.get(key) for key in ("member_id", "birth_date", "given_name", "family_name"))
                and prebooking.matches_identity(payload, bound)):
            ecw_policy = await prebooking_runtime.required("read_ecw_policy", lambda:
                prebooking_ecw.corroborate(practice_id, bound, payer, service_date))
            prebooking_ecw.update_policy_multiplicity(details, ecw_policy or {})
        if scheduling.get("medicare_secondary"):
            scheduling["hets_msp"] = True
        if enrollment := scheduling.get("medicare_advantage"):
            route = await _private_medical_route(client, details, payer, enrollment, ecw_policy or {},
                                                context or {}, service_date, inquiry_date, check_ids,
                                                allow_discovery=allow_discovery, practice_id=practice_id)
            if route:
                from app.insurance.prebooking_secondary import medicare_member_identifier, scoped_hets_protection
                protection = scoped_hets_protection(payload, details, provider["npi"], service_date, inquiry_date,
                                                    request_date_verified=True)
                mbi = details.get("member_id")
                details, payer, provider, response, ecw_policy = route
                if (protection["status"] == "qmb" or protection["status"] == "not_qmb"
                        and identity.normalized(medicare_member_identifier(response["payload"], details)) == identity.normalized(mbi)):
                    response["payload"] = {**response["payload"], "_prebooking_medicare_protection": protection}
                enrollment["private_coverage_checked"] = True
            else:
                enrollment["private_coverage_checked"] = False
        elif ((msp := scheduling.get("medicare_secondary")) and stedi_payers.active_part_b_271(payload, service_date)
              and not details.get("_prebooking_payer_identity_conflict")):
            from app.insurance import prebooking_msp
            await prebooking_msp.verify(client, details, payer, msp, ecw_policy or {}, context or {}, service_date,
                inquiry_date, check_ids, allow_discovery=allow_discovery, practice_id=practice_id)
    elif (prebooking_requirements.same_payer(payload, payer) and prebooking.matches_identity(payload, details)
          and (payload.get("provider") or {}).get("npi") == provider["npi"]
          and prebooking.evaluate(payload, details, service_date)["status"] == "active_today"):
        names = commercial.plan_details(payload).get("names") or []
        product = insurance_product.classify(names)
        if product.startswith("medicare_advantage_"):
            name = next((name for name in names if insurance_product.is_medicare_advantage([name])), "")
            label_type = re.search(r"\b(PPO|HMO|POS|PFFS|MSA)\b", name, re.I)
            scheduling["medicare_advantage"] = {
                "insurer": payer["displayName"], "plan_type": (_MA_PLAN_TYPES.get(product) or prebooking.plan_type(payload)
                                                              or (label_type[1].upper() if label_type else None)),
                "plan_name": name or None, "private_coverage_checked": True,
            }
        if reported_medicare_part_b_secondary(payload, service_date):
            scheduling["medicare_secondary"] = {"primary_payer": payer["displayName"], "reason": "unknown"}
    if scheduling.get("hets_msp"):
        response = {**response, "payload": {**prebooking_recovery.payload_of(response), "_prebooking_hets_msp": True}}
    return details, payer, provider, response, scheduling, ecw_policy


def unresolved_advantage(scheduling: dict) -> bool:
    return bool((ma := scheduling.get("medicare_advantage")) and not ma.get("private_coverage_checked"))


def scheduling_result(evidence: dict, network: str, coverage: str | None, *, conflict: bool) -> dict | None:
    if not evidence:
        return None
    ma = evidence.get("medicare_advantage")
    secondary = evidence.get("medicare_secondary")
    if secondary:
        secondary = {key: secondary[key] for key in ("primary_payer", "reason", "primary_plan_name",
                     "primary_network_status", "primary_order_corroborated") if key in secondary}
    status = "do_not_schedule" if ma and network == "out_of_network" else "verification_required"
    if ma:
        ma = {**{key: ma[key] for key in ("insurer", "plan_type", "plan_name") if key in ma},
              "network_status": network,
              "insurer": ma.get("insurer") or "Insurer unconfirmed",
              "can_confirm": bool(ma.get("insurer") and not ma.get("conflicting")
                                  and not conflict and ma.get("private_coverage_checked") and coverage == "active_today")}
    return {"medicare_advantage": ma, "medicare_secondary": secondary, "status": status,
            "confirmation_token": None}


async def recover_dated(client, details: dict, payer: dict, provider: dict, response: dict, service_date: str,
                        inquiry_date: str | None, lines: list[dict], context: dict | None, check_ids: list[str]) -> dict:
    """Try alternate date-qualified evidence before classifying the result."""
    if inquiry_date and response.get("outcome") == "complete" and not prebooking.confirmed_service_category(
            prebooking_recovery.payload_of(response), "30", service_date, lines, provider, context, explicit_date=True):
        from app.insurance.prebooking_evidence import recover_dated_scope
        if dated := await recover_dated_scope(client, details, payer, provider, prebooking_recovery.payload_of(response),
                                             service_date, lines, context, check_ids):
            response = dated
    return response


def apply_scheduling(result: dict) -> dict:
    evidence = result.pop("_medicare_scheduling_evidence", {})
    scheduling = scheduling_result(evidence, result.get("network_status", "unknown"),
        (result.get("coverage") or {}).get("status"),
        conflict=(result.get("network_evidence") or {}).get("decision") == "conflicting_network_evidence")
    if scheduling:
        # Insurance confirmation is independent of service readiness and claim pricing.
        scope = result.get("_pricing_scope") or {}
        source, benefits = scope.get("source") or {}, scope.get("benefits") or {}
        ma = scheduling.get("medicare_advantage") or {}
        if (ma.get("can_confirm") and ma.get("network_status") == "in_network"
                and not scheduling.get("medicare_secondary") and not evidence.get("hets_msp")
                and (evidence.get("medicare_advantage") or {}).get("bill_option") not in {"A", "1"}
                and identity.patient_benefits_bound(scope.get("comparison") or {})
                and source.get("payer_plan_bound") and (source.get("rendering_provider") or {}).get("npi")
                and source.get("location_id") and benefits.get("active") is True
                and benefits.get("service_date_matches") is not False
                and network_participation.verified_in_network(benefits)
                and not any(benefits.get(key) for key in ("has_secondary", "reported_secondary_payer", "resolved_secondary",
                         "medicare_part_b_secondary", "source_errors", "coverage_dates_invalid",
                         "coverage_status_conflict", "historical_only"))
                and "secondary_coverage" not in (result.get("financial_gaps") or [])):
            scheduling["status"] = "verified"
        result["medicare_scheduling"] = scheduling
    return evidence


def hold_collection(result: dict, collection: dict, evidence: dict) -> bool:
    ma = evidence.get("medicare_advantage")
    scheduling = result.get("medicare_scheduling") or {}
    if scheduling.get("status") == "do_not_schedule":
        reason = "The provider is out of network for this Medicare Advantage plan. Do not collect an insured advance."
        gap = "medicare_advantage_out_of_network"
    elif ma and not ma.get("private_coverage_checked"):
        reason = "Verify the private Medicare plan's eligibility and network before collecting."
        gap = "medicare_advantage_eligibility"
    elif evidence.get("hets_msp") or ma and ma.get("bill_option") in {"A", "1"}:
        msp = evidence.get("medicare_secondary") or {}
        if msp.get("primary_order_corroborated"):
            reason = "The primary plan is active and reports Medicare Part B as secondary. Reconcile the remaining share after both payers process the claim."
        elif msp.get("primary_plan_name"):
            reason = "The primary plan is active. Verify payer order and the amount remaining after coordination before collecting."
        else:
            reason = "Verify which payer administers the planned services and how the coverage coordinates before collecting."
        gap = "secondary_coverage"
    else:
        return False
    result.update(patient_min_cents=None, patient_max_cents=None, plan_total_cents=None,
                  collection_blocker=reason,
                  lines=[{**line, "patient_cents": None} for line in result.get("lines") or []])
    result["recovery_reason"] = gap
    collection.update(amount_cents=None, basis="clinic_claim_deferral", components=None, reason=reason)
    return True
