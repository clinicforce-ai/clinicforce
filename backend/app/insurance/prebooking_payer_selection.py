"""Resolve an unsaved card administrator through Stedi without submitting PHI."""

import asyncio
import re

import httpx

from app.insurance import stedi_payers


async def resolve(payer_id: str, insurer_text: str, support: str | None,
                  api_key: str) -> dict | None:
    text = insurer_text.strip()
    payer = (await stedi_payers.search_payer("", [payer_id], api_key)
             if payer_id else await stedi_payers.search_payer(text, [], api_key)
             if text else None)
    if not payer and payer_id and support == "NOT_SUPPORTED":
        payer = await stedi_payers.unsupported_payer(payer_id, api_key)
    if not payer and not payer_id and text:
        candidates = await stedi_payers.payer_suggestions(text, api_key)
        exact = [row for row in candidates if row["name"].casefold() == text.casefold()]
        if len(exact) == 1 and exact[0].get("eligibility_support") == "NOT_SUPPORTED":
            payer = await stedi_payers.unsupported_payer(exact[0]["id"], api_key)
    return payer


def apply_registration(details: dict, policy: dict | None, payer: dict | None) -> None:
    """Fill omitted fields from the chart and preserve independently submitted policy details."""
    from app.insurance import identity, prebooking_ecw

    if not policy or not policy.get('member_id') or not payer:
        return
    if not prebooking_ecw.matches_payer(policy.get('insurer_text') or '', payer):
        details['_fresh_payer_identity'] = True
        return
    details['_recovered_ecw_policy'] = policy
    if (policy.get('relationship') == 'dependent' and not details.get('subscriber_given_name')
            and not details.get('subscriber_family_name')):
        details['relationship'] = 'dependent'
    keys = ['given_name', 'family_name', 'member_id', 'relationship']
    if details.get('relationship') == 'dependent':
        keys.extend(['subscriber_given_name', 'subscriber_family_name', 'subscriber_birth_date'])
    for key in keys:
        if not policy.get(key):
            continue
        if not details.get(key):
            details[key] = policy[key]
        else:
            normalize = identity.birth_date if key.endswith('birth_date') else identity.normalized
            if normalize(details[key]) != normalize(policy[key]):
                details['_fresh_payer_identity'] = True


async def reconcile_patient_route(practice_id: str, details: dict, payer: dict | None, api_key: str,
                                  service_date: str | None = None, *, allowed_npis: set[str] | None = None,
                                  rendering_npi: str | None = None, billing_npi: str | None = None) -> tuple[dict, dict | None]:
    """Use separately bound previous policy evidence before the first paid request."""
    from app.insurance import prebooking_patient_route, prebooking_requirements

    member = details.get('member_id') or ''
    if not member or not details.get('birth_date'):
        return details, payer
    mbi = prebooking_requirements.mbi_format(member)
    recovered = await prebooking_patient_route.retained(practice_id, details, payer, api_key)
    medicare = stedi_payers.original_medicare_route(payer)
    needs_names = not all(details.get(key) for key in ('given_name', 'family_name'))
    if recovered and (not payer or not prebooking_requirements.same_route(payer, recovered[1]) or medicare and needs_names):
        return recovered
    # Literal prefixes are advisory; the exact-history search works for every
    # member format, including numeric identifiers and MBIs.
    name = str((payer or {}).get('displayName') or '').casefold()
    mismatch = (('blue' in name and re.fullmatch(r'W[0-9]{9}', member, re.I))
                or ('aetna' in name and re.fullmatch(r'[A-Z]{3}[0-9A-Z]{5,16}', member, re.I))
                or mbi and not medicare or medicare and not mbi)
    unsupported = not payer or (payer.get('transactionSupport') or {}).get('eligibilityCheck') == 'NOT_SUPPORTED'
    if allowed_npis and (mismatch or unsupported or medicare and needs_names or recovered and needs_names):
        try:
            candidate = await asyncio.wait_for(prebooking_patient_route.recent_receipts(
                details, payer or {}, api_key, allowed_npis,
                allow_pattern=bool(not mbi and prebooking_patient_route.member_pattern(member) and (mismatch or unsupported)),
                npi=rendering_npi, billing_npi=billing_npi, day=service_date,
                selected_only=bool(recovered and not (mismatch or unsupported or medicare))), 42)
        except TimeoutError:
            candidate = None
        if candidate and (candidate[0].get('_prebooking_prior_general_reply') or not payer
                          or medicare and needs_names
                          or not prebooking_requirements.same_route(payer, candidate[1])):
            return candidate
    # A carrier name supplied without a directory selection can refer to an
    # administrator with a different route. Use only exact current-date,
    # provider- and patient-bound active receipts to correct that ambiguity.
    if (payer and not recovered and not (mismatch or unsupported or medicare)
            and not details.get('payer_id') and details.get('insurer_text') and service_date and allowed_npis):
        try:
            candidate = await asyncio.wait_for(prebooking_patient_route.recent_receipts(
                details, payer, api_key, allowed_npis, npi=rendering_npi, billing_npi=billing_npi,
                day=service_date, route_day_only=True), 12)
        except TimeoutError:
            candidate = None
        if candidate and candidate[0].get('_prebooking_route_recovery_outcome') == 'exact_date_bound_route':
            return candidate
    # A selected, valid CMS route already has a dedicated identity-recovery
    # path downstream. Chart lookup here is for unresolved routing only.
    if (unsupported or mismatch) and service_date:
        chart = await prebooking_patient_route.chart_route(practice_id, details, payer, api_key, service_date)
        if chart:
            return chart
    return details, payer


async def ordered_coverage(client, practice_id, details, payer, provider, reply, policy, context, day, inquiry_date, ids):
    """If the caller entered policy two, investigate its linked primary before pricing."""
    from app.insurance import (identity, prebooking, prebooking_ecw, prebooking_identity,
                               prebooking_patient_route, prebooking_recovery, prebooking_requirements,
                               prebooking_runtime)
    from app.logs.collection_audit import collection_event

    original = details, payer, provider, reply, policy
    payload = prebooking_recovery.payload_of(reply)
    bound = prebooking.fill_payer_name(payload, details)
    if (not context or not prebooking.matches_identity(payload, bound)
            or not prebooking_requirements.same_payer(payload, payer)
            or prebooking.evaluate(payload, bound, day)["status"] != "active_today"):
        return original
    if not (policy or {}).get("member_id"):
        async def read_policy():
            linked = await prebooking_ecw.policy(practice_id, bound, day)
            return linked or await prebooking_ecw.corroborate(practice_id, bound, payer, day)

        policy = await prebooking_runtime.required("read_ecw_policy", read_policy)
        if policy:
            prebooking_ecw.update_policy_multiplicity(details, policy)
        original = details, payer, provider, reply, policy
    if not policy or policy.get("order") != 2 or policy.get("active_count") != 2:
        return original
    other = policy.get("other_policies") or []
    source = policy.get("source") or {}
    if (len(other) != 1 or other[0].get("order") != 1 or policy.get("service_date") != day
            or not source.get("_patient_id") or not source.get("coverage_id")
            or not prebooking_ecw.matches_payer(policy.get("insurer_text") or "", payer)
            or identity.normalized(policy.get("member_id")) != identity.normalized(details.get("member_id"))):
        return original
    primary = other[0]
    linked = primary.get("source") or {}
    if (not linked.get("coverage_id") or linked["coverage_id"] == source["coverage_id"]
            or linked.get("_patient_id") != source["_patient_id"] or not primary.get("member_id")
            or any(not bound.get(key) or identity.normalized(primary.get(key)) != identity.normalized(bound[key])
                   for key in ("given_name", "family_name"))):
        return original
    scope = {key: details[key] for key in ("birth_date", "reason", "visit_type", "remote_pos", "collection_blocker",
             "telehealth_modality", "_prebooking_hets_visit_scope", "_prebooking_office_visit_scope",
             "_planning_question", "appointment_id") if key in details}
    scope.update(prebooking_identity._projection(primary), member_id=primary["member_id"])
    api_key = client.settings.api_key
    resolved = await prebooking_patient_route.verified_chart(primary, scope, payer, api_key)
    if not resolved:
        return original
    scope, route = resolved
    if (stedi_payers.original_medicare_route(route) or prebooking_recovery.unsupported(route)
            or prebooking_requirements.same_route(route, payer) and
            identity.normalized(scope["member_id"]) == identity.normalized(details["member_id"])):
        return original
    try:
        selected, checked = await prebooking_runtime.required("stedi_eligibility", lambda:
            prebooking_recovery.general_check(client, scope, route, context.get("rendering_npi"),
                context.get("billing_npi"), api_key, inquiry_date, ids))
    except (httpx.HTTPError, ValueError, TypeError):
        return original
    result = prebooking_recovery.payload_of(checked)
    if (checked.get("outcome") != "complete" or selected.get("npi") != context.get("rendering_npi")
            or (result.get("provider") or {}).get("npi") != selected.get("npi")
            or not prebooking_requirements.same_payer(result, route) or not prebooking.matches_identity(result, scope)
            or prebooking.evaluate(result, scope, day)["status"] != "active_today"):
        return original
    secondary = {key: value for key, value in policy.items() if key != "other_policies"}
    ordered = {**primary, "service_date": day, "multiple": True, "active_count": 2, "other_policies": [secondary]}
    prebooking_ecw.update_policy_multiplicity(scope, ordered)
    collection_event("prebooking_recovery_attempt", stage="eligibility", source="primary_policy", outcome="matched")
    return scope, route, selected, checked, ordered


async def correct_incomplete_office(client, details, payer, provider, response, day, today, inquiry_date, ids, lines):
    """Ask about the selected office CPT once after an inconclusive medical answer."""
    from app.insurance import commercial, prebooking, prebooking_recovery, prebooking_requirements

    prior = prebooking_recovery.payload_of(response)
    scope = details.get("_prebooking_office_visit_scope")
    if (day < today or not scope or len(lines) != 1 or response.get("outcome") != "complete"
            or response.get("retained_request_scope") or response.get("submission_state") == "uncertain"
            or stedi_payers.original_medicare_route(payer) or not prior.get("id")
            or commercial.eligibility_errors(prior) or prebooking_recovery.warning_actions(prior)
            or not prebooking_requirements.same_payer(prior, payer)
            or not prebooking.matches_identity(prior, details)
            or not provider.get("npi") or (prior.get("provider") or {}).get("npi") != provider["npi"]):
        return None
    reply = await prebooking_recovery.check(client, details, payer, provider, inquiry_date, ids,
                                            procedure=lines[0], pos=scope["pos"])
    if reply.get("outcome") == "retained_receipt_conflict" or reply.get("submission_state") == "uncertain":
        return reply
    fresh = prebooking_recovery.payload_of(reply)
    if (reply.get("outcome") != "complete" or not prebooking_requirements.same_payer(fresh, payer)
            or (fresh.get("provider") or {}).get("npi") != provider["npi"]
            or not prebooking.matches_identity(fresh, details) or prebooking_recovery.warning_actions(fresh)
            or prebooking.evaluate(fresh, details, day)["status"] != "active_today"):
        return None
    return reply


def receipt_scopes(lines: list[dict], context: dict | None, *, provisional: bool) -> dict:
    return {'_prebooking_hets_visit_scope': hets_visit_scope(lines, context, provisional=provisional),
            '_prebooking_office_visit_scope': office_visit_scope(lines, context, provisional=provisional)}


def office_visit_scope(lines: list[dict], context: dict | None, *, provisional: bool) -> dict | None:
    """A booked office STC is evidence for this encounter only."""
    from app.insurance import visit_estimate

    if (provisional or len(lines) != 1 or (context or {}).get('status') != 'verified'
            or context.get('place_of_service') != '11'):
        return None
    line = lines[0]
    if (not line.get('confirmed') or line.get('units') != 1 or line.get('modifiers')
            or visit_estimate.clinical_group(line['code']) != 'visit'
            or visit_estimate.service_type(line['code'], {}) != '98'):
        return None
    return {'pos': '11', 'service_types': ['30', '98'], 'office_only': True}


def hets_visit_scope(lines: list[dict], context: dict | None, *, provisional: bool) -> dict | None:
    """Build the booked HETS category set from confirmed services and verified POS."""
    from app.insurance import visit_estimate

    pos = (context or {}).get('place_of_service')
    if (not lines or provisional or (context or {}).get('status') != 'verified'
            or pos not in {'11', '02', '10'} or not all(line.get('confirmed') for line in lines)):
        return None
    categories = {visit_estimate.service_type(line['code'], {}) for line in lines}
    if None in categories:
        return None
    return {'service_types': sorted(categories | {'30'}), 'pos': pos}
