"""Bounded insurance recovery for one prospective visit."""
from __future__ import annotations

import asyncio
import os
import re
from time import monotonic
from typing import Callable

import httpx
from fastapi.concurrency import run_in_threadpool

from app.insurance import prebooking_runtime, prebooking_transaction_lookup, prebooking_patient_route
from app.core import clinic_store
from app.logs.collection_audit import collection_event
from app.insurance import (commercial, identity, prebooking, prebooking_271, prebooking_agent,
                           prebooking_card_evidence, prebooking_diagnostics, prebooking_discovery, prebooking_ecw, prebooking_identity, prebooking_knowledge, prebooking_member_correction,
                           prebooking_requirements, stedi_payers)
from app.insurance.prebooking_discovery import recover_policy as discover
from app.insurance.prebooking_identity_correction import normalize_member
from app.insurance.prebooking_rejections import (IDENTITY_CODES, PROVIDER_CODES, CONNECTIVITY_CODES, ROUTING_CODES,
    codes, correctable, error_facts, failure_kind, payload_of, warning_actions, _followup)

def track_check(ids: list[str], reply: dict) -> None:
    for check_id in [payload_of(reply).get("id"), *(reply.get("receipt_ids") or [])]:
        if isinstance(check_id, str) and re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", check_id) and check_id not in ids:
            ids.append(check_id)

def procedure_scope_rejected(reply: dict) -> bool:
    rejected = codes(payload_of(reply))
    return bool(rejected and rejected <= PROVIDER_CODES | ROUTING_CODES)

def _retryable(reply: dict) -> bool:
    if reply.get("submission_state") == "uncertain":
        return False
    status = reply.get("http_status")
    payload = payload_of(reply)
    rejected = codes(payload)
    if rejected and rejected <= CONNECTIVITY_CODES | {"79"} and rejected & CONNECTIVITY_CODES:
        actions = {_followup(row) for row in commercial.eligibility_errors(payload)}
        return actions <= {"", "P", "R", "PLEASERESUBMITORIGINALTRANSACTION", "RESUBMISSIONALLOWED"}
    if reply.get("submission_state") == "unsubmitted":
        return True
    return status == 429 and not rejected and not payload.get("id")

async def check(client, details: dict, payer: dict, provider: dict, inquiry_date: str | None,
                ids: list[str], category: str = "30", *, retry: bool = False,
                medicare_surname_only: bool = False,
                procedure: dict | None = None, pos: str | None = None,
                after_credential_refresh: bool = False, retained_lookup: bool = True, retained_reply: dict | None = None) -> dict:
    if prebooking_requirements.missing(details, payer):
        return {"outcome": "preflight_blocked", "message": "This payer requires additional patient or subscriber details."}
    body = prebooking.request_body(details, payer, provider, service_type=category, service_date=inquiry_date)
    if procedure:
        code = procedure["code"]
        service = {"system": "CPT" if code.isdigit() else "HCPCS", "value": code}
        body["encounter"]["services"] = [service]
        if pos:
            body["encounter"]["placeOfService"] = {"code": pos}
    if medicare_surname_only and stedi_payers.original_medicare_route(payer):
        body["subscriber"]["name"]["person"].pop("firstName")
    for attempt in range(2 if retry else 1):
        start = monotonic()
        try:
            reply = await prebooking_transaction_lookup.check_eligibility(
                client, body, details, payer, inquiry_date, enabled=retained_lookup,
                targeted=category != "30" or bool(procedure), preloaded=retained_reply,
                retry_number=attempt + 2 if after_credential_refresh else attempt)
        except (httpx.HTTPError, ValueError, TypeError):
            reply = {"outcome": "unavailable"}
        track_check(ids, reply)
        payload = payload_of(reply)
        if any(key.startswith("_") for key in payload):
            payload = {key: value for key, value in payload.items() if not key.startswith("_")}
            reply = {**reply, "payload": payload}
        if raw_errors := prebooking_271.rejection_rows(payload):
            # Preserve raw AAA restrictions that the structured projection omitted.
            structured = commercial.eligibility_errors(payload)
            signatures = {(tuple(sorted(codes({"errors": [row]}))), row.get("location"), _followup(row)) for row in structured}
            additions = [row for row in raw_errors if (tuple(sorted(codes({"errors": [row]}))), row.get("location"), _followup(row)) not in signatures]
            if additions:
                payload = {**payload, "errors": [*(payload.get("errors") or []), *additions]}
                reply = {**reply, "payload": payload}
        if reply.get("outcome") == "complete":
            payload = prebooking_requirements.bind_route(payload, payer)
            if (not commercial.eligibility_errors(payload) and not warning_actions(payload)
                    and prebooking_requirements.same_payer(payload, payer)):
                payload = prebooking_271.recover_self_subscriber(payload, details, provider["npi"])
            reply = {**reply, "payload": payload}
        # A completed bound response can omit the provider echo. Never broaden contradictory raw evidence.
        bound_details = prebooking.fill_payer_name(payload, details) if reply.get("outcome") == "complete" else details
        if (reply.get("outcome") == "complete" and not (payload.get("provider") or {}).get("npi")
                and not commercial.eligibility_errors(payload) and not warning_actions(payload)
                and prebooking_requirements.same_payer(payload, payer)
                and all(bound_details.get(key) for key in ("given_name", "family_name", "birth_date", "member_id"))
                and prebooking.matches_identity(payload, bound_details)
                and prebooking_271.raw_provider_npis(payload) <= {provider["npi"]}):
            payload = {**payload, "provider": {**(payload.get("provider") or {}), "npi": provider["npi"]},
                       "_prebooking_provider_binding": "original_request"}
            reply = {**reply, "payload": payload}
            collection_event("prebooking_evidence_received", stage="eligibility", source="original_request",
                             outcome="provider_scope_recovered")
        if reply.get("outcome") == "complete" and inquiry_date:
            from app.insurance import prebooking_aetna_snapshot
            payload = prebooking_aetna_snapshot.bind_request(payload, details, payer, provider["npi"], inquiry_date)
            reply = {**reply, "payload": payload}
        if reply.get("outcome") == "complete":
            from app.insurance import prebooking_bootstrap, prebooking_variable_copay, provider_specialty
            if prebooking_variable_copay.needs_proof(payload):
                payload = prebooking_variable_copay.bind_request(payload, body, details, provider["npi"],
                    inquiry_date or prebooking_bootstrap.today(), implicit_current_day=not inquiry_date, payer_route=payer,
                    provider_role=provider_specialty.office_role(provider.get("roles") or []))
                reply = {**reply, "payload": payload}
        if (category == "30" and reply.get("outcome") == "complete" and stedi_payers.original_medicare_route(payer)
                and not commercial.eligibility_errors(payload)
                and not prebooking_requirements.same_payer(payload, payer)):
            reply = {**reply, "outcome": "payer_mismatch"}
        collection_event("prebooking_recovery_attempt", stage="eligibility", source="stedi",
                         query_kind="general_medical" if category == "30" and not procedure else "cpt_benefits" if procedure else "service_benefits",
                         outcome=reply.get("outcome"), http_status=reply.get("http_status"),
                         reason_code=failure_kind(reply) if reply.get("outcome") != "complete" else None,
                         duration_ms=round((monotonic() - start) * 1000), count=attempt + 1)
        for code in sorted(codes(payload))[:8]:
            collection_event("prebooking_payer_rejection", stage="eligibility", source="stedi",
                             outcome="payer_rejected", status=f"aaa_{code}",
                             reason_code=failure_kind(reply))
        if attempt or not retry or reply.get("_corrected_request") or not _retryable(reply):
            return reply
        await asyncio.sleep(0.5)

async def general_check(client, details: dict, payer: dict, rendering_npi: str | None,
                        billing_npi: str | None, api_key: str, inquiry_date: str | None,
                        ids: list[str], *, provider_fields: dict | None = None, retained_lookup: bool = True) -> tuple[dict, dict]:
    npi = billing_npi if stedi_payers.original_medicare_route(payer) else rendering_npi
    if not clinic_store.valid_npi(str(npi or "")):
        return {}, {"outcome": "unavailable", "message": "ClinicForce has no eligible provider NPI for this payer."}
    try:
        if stedi_payers.enrollment_required(payer) and not await stedi_payers.eligibility_enrolled(
                payer["stediId"], npi, api_key):
            return {}, {"outcome": "unavailable", "message": stedi_payers.enrollment_error(payer)}
    except (httpx.HTTPError, ValueError, TypeError):
        return {}, {"outcome": "unavailable", "message": "Payer enrollment could not be established."}
    provider = {"npi": npi, **(provider_fields or {})}
    if details.get("remote_pos"):
        provider["prebooking_pos"] = details["remote_pos"]
    if details.get('_fresh_payer_identity'):
        retained_lookup = False
    if retained_lookup and (prior := prebooking_patient_route.consume_prior(details, payer, provider, inquiry_date)):
        track_check(ids, prior)
        return provider, prior
    if retained_lookup and (booked := await prebooking_transaction_lookup.retained_hets_visit(client, details, payer, provider, inquiry_date)):
        track_check(ids, booked)
        return provider, booked
    return provider, await check(client, details, payer, provider, inquiry_date, ids, retry=True, retained_lookup=retained_lookup)

def unsupported(payer: dict) -> bool:
    return (payer.get("transactionSupport") or {}).get("eligibilityCheck") == "NOT_SUPPORTED"

async def try_unsupported_route(details, payer, npi, api_key, today, day, *, allow_discovery, discovery_used):
    if (allow_discovery and not discovery_used and clinic_store.valid_npi(str(npi or ""))
            and details.get("given_name") and details.get("family_name")):
        discovery_used = True
        alternate = await prebooking_runtime.required("insurance_discovery", lambda:
            discover(details, npi, api_key, day, payer))
        if alternate and not unsupported(alternate[1]) and prebooking_requirements.date_supported(alternate[1], today, day):
            matched, route = alternate
            return prebooking_requirements.normalize_member(matched, route), route, discovery_used
    return details, payer, discovery_used

async def benefits_administrator(payload: dict, payer: dict, npi: str,
                                 api_key: str) -> dict | None:
    plan = commercial.plan_details(payload)
    verifier = plan.get("verification_payer") or {}
    name, payer_id = verifier.get("name"), verifier.get("payer_id")
    if not name or not payer_id or payer_id in {payer.get("stediId"), payer.get("primaryPayerId")}:
        return None
    try:
        routed = await stedi_payers.search_payer(name, [payer_id], api_key)
        if (not routed or not stedi_payers._same_name(name, routed.get("displayName") or "", [])
                or routed.get("stediId") == payer.get("stediId")
                or stedi_payers.original_medicare_route(routed)):
            return None
        if stedi_payers.enrollment_required(routed) and not await stedi_payers.eligibility_enrolled(
                routed["stediId"], npi, api_key):
            return None
        return routed
    except (httpx.HTTPError, ValueError, TypeError):
        return None
async def recover(client, details: dict, trial_details: dict, payer: dict, provider: dict,
                  response: dict, check_ids: list[str], *, practice_id: str,
                  rendering_npi: str | None, billing_npi: str | None, api_key: str,
                  service_date: str, today: str, inquiry_date: str | None, origin_ip_chain: str | None,
                  trial_coverage: str, discovery_used: bool, can_read_clinic_identity: bool,
                  staff_check: bool, on_start: Callable[[], None],
                  provider_context: dict | None = None, prior_identity=None, owner_id: str | None = None):
    payload, failure = payload_of(response), failure_kind(response)
    attempted = [prebooking.request_body(details, payer, provider or {"npi": ""}, service_date=inquiry_date)]
    known_payer, chart_demographics, identity_resolution = payer, {}, prior_identity
    if prior_identity:
        details.update(_prebooking_identity_recovery_outcome=prior_identity.outcome, identity_dependencies=list(prior_identity.dependencies))
    async def confirm_candidate(candidate_details, candidate_payer, *, chart_replacement=False, provider_fields=None):
        candidate_details = prebooking_requirements.normalize_member(candidate_details, candidate_payer)
        if prebooking_requirements.missing(candidate_details, candidate_payer) or (
                (candidate_payer.get("transactionSupport") or {}).get("eligibilityCheck") == "NOT_SUPPORTED"):
            return None
        if (stedi_payers.original_medicare_route(candidate_payer) and not origin_ip_chain
                or not prebooking_requirements.date_supported(candidate_payer, today, service_date)):
            return None
        candidate_npi = billing_npi if stedi_payers.original_medicare_route(candidate_payer) else rendering_npi
        proposed = prebooking.request_body(candidate_details, candidate_payer,
            {"npi": candidate_npi, **(provider_fields or {}), "prebooking_pos": candidate_details.get("remote_pos")},
            service_date=inquiry_date)
        if prebooking_requirements.same_route(candidate_payer, payer):
            proposed["payerId"] = payer["stediId"]
        if proposed in attempted:
            return None
        attempted.append(proposed)
        candidate_provider, candidate = await general_check(client, candidate_details,
            candidate_payer, rendering_npi, billing_npi, api_key, inquiry_date, check_ids,
            **({"provider_fields": provider_fields} if provider_fields else {}))
        if candidate.get("outcome") == "retained_receipt_conflict":
            return candidate_details, candidate_payer, candidate_provider, candidate
        fresh = payload_of(candidate)
        if (candidate.get("outcome") != "complete" or not prebooking_requirements.same_payer(fresh, candidate_payer)
                or (fresh.get("provider") or {}).get("npi") != candidate_provider.get("npi")):
            return None
        resolved_details = prebooking.fill_payer_name(fresh, candidate_details)
        status = prebooking.evaluate(fresh, resolved_details, service_date)['status']
        if status == 'inactive_today' and (not prebooking_requirements.same_route(candidate_payer, payer) or identity.normalized(candidate_details.get('member_id')) != identity.normalized(details.get('member_id'))):
            return resolved_details, candidate_payer, candidate_provider, candidate
        if status != "active_today":
            if not (fresh.get("x12") and candidate_provider.get("npi")):
                return None
            recovered = await run_in_threadpool(prebooking_271.recover, fresh, candidate_details, candidate_provider["npi"])
            if not recovered or prebooking.evaluate(recovered, prebooking.fill_payer_name(recovered, candidate_details), service_date)["status"] != "active_today":
                returned_member = (fresh.get("subscriber") or {}).get("memberId")
                if chart_replacement and returned_member and identity.normalized(returned_member) != identity.normalized(candidate_details["member_id"]):
                    details["_prebooking_payer_identity_conflict"] = True
                return None
            candidate = {**candidate, "payload": recovered}
        return candidate_details, candidate_payer, candidate_provider, candidate

    async def pursue_inactive(result, *, check_chart=False):
        if not result or prebooking.evaluate(payload_of(result[3]), result[0], service_date)['status'] != 'inactive_today':
            return result
        if check_chart:
            chart = await prebooking_patient_route.current_chart_candidate(practice_id, result[0], result[1], api_key, service_date, rendering_npi, billing_npi)
            result = (await confirm_candidate(*chart) if chart else None) or result
        if not discovery_used and prebooking.evaluate(payload_of(result[3]), result[0], service_date)['status'] == 'inactive_today':
            async def replacement_discovery():
                return await discover(result[0], rendering_npi, api_key, service_date, result[1], replacement=True)
            investigation = prebooking_agent.Recovery(stage="identity", max_actions=1)
            found = await investigation.run({"insurance_discovery": replacement_discovery},
                {"cause": "coverage_inactive", "coverage_status": "inactive_today", "identity_resolved": True})
            if investigation.stop_reason == "request_deadline":
                raise asyncio.TimeoutError
            verified = await confirm_candidate(*found) if found else None
            result[0]['_prebooking_discovery_recovery_outcome'] = 'verified' if verified and prebooking.evaluate(payload_of(verified[3]), verified[0], service_date)['status'] == 'active_today' else 'no_verified_replacement'
            if verified and (verified[3].get('outcome') == 'retained_receipt_conflict' or result[0]['_prebooking_discovery_recovery_outcome'] == 'verified'):
                return verified
        return result

    def preserve_identity(resolved):
        details.update(_prebooking_identity_recovery_outcome=resolved.outcome, identity_dependencies=list(resolved.dependencies))
        if resolved.outcome == "conflict":
            details["_prebooking_payer_identity_conflict"] = details["_prebooking_identity_lookup_conflict"] = True
        if not resolved.details or resolved.outcome != "matched":
            return False
        if any(details.get(field) and resolved.details.get(field) and
               identity.normalized(details[field]) != identity.normalized(resolved.details[field])
               for field in ("given_name", "family_name")):
            details["_prebooking_identity_recovery_outcome"] = "conflict"
            details["_prebooking_identity_lookup_conflict"] = details["_prebooking_payer_identity_conflict"] = True
            return False
        details.update(resolved.details)
        if resolved.policy:
            details.update(deposit_protected=bool(resolved.policy.get("multiple")),
                           ecw_multiple_policies=bool(resolved.policy.get("multiple")),
                           _recovered_ecw_policy=resolved.policy)
        return True

    async def recover_identity():
        nonlocal identity_resolution
        identity_resolution = prebooking_identity.Resolution("unavailable")
        details["_prebooking_identity_recovery_outcome"] = "unavailable"
        if full_identity_search:
            from app.insurance import prebooking_identity_recovery
            identity_resolution = await prebooking_identity_recovery.discover(practice_id, details, payer, service_date,
                allow_demographic_fallback=can_correct)
        else:
            identity_resolution = await prebooking_identity.resolve(practice_id, details, payer, service_date)
        if not preserve_identity(identity_resolution):
            return None
        policy = identity_resolution.policy or {}
        if policy.get('insurer_text') and not prebooking_ecw.matches_payer(policy['insurer_text'], known_payer):
            alternate = await prebooking_patient_route.verified_chart(policy, details, known_payer, api_key)
            return await pursue_inactive(await confirm_candidate(*alternate), check_chart=True) if alternate else None
        if failure == "provider_access":
            return None  # A name change alone cannot resolve provider access.
        return await confirm_candidate(dict(details), known_payer)

    async def recover_chart_policy():
        nonlocal identity_resolution
        if trial_coverage == 'inactive_today' and prebooking.matches_identity(payload, trial_details) and prebooking_requirements.same_payer(payload, payer) and (payload.get('provider') or {}).get('npi') == provider.get('npi'):
            current = await prebooking_patient_route.current_chart_candidate(practice_id, trial_details, payer, api_key, service_date, rendering_npi, billing_npi)
            if current and (verified := await confirm_candidate(*current)):
                return await pursue_inactive(verified)
        if identity_resolution is None:
            identity_resolution = await prebooking_identity.resolve(practice_id, details, payer, service_date)
        resolved = identity_resolution
        if resolved.outcome == "conflict":
            preserve_identity(resolved)
            return None
        if not resolved.retained_payer_identity or not resolved.details:
            return None
        bound = resolved.details
        if any(details.get(field) and identity.normalized(details[field]) != identity.normalized(bound.get(field))
               for field in ("given_name", "family_name")):
            return None
        chart_payer = {**payer, "names": list(dict.fromkeys([*(payer.get("names") or []), *(bound.get("_retained_payer_labels") or [])]))}
        current = await prebooking_ecw.replacement_policy(practice_id, {**details, **bound}, chart_payer, service_date)
        if (not current or not current.get("member_id") or not current.get("source")
                or not prebooking_ecw.matches_payer(current.get("insurer_text") or "", chart_payer)
                or identity.normalized(current["member_id"]) == identity.normalized(details["member_id"])):
            return None
        proposed = {**details, **prebooking_identity._projection(current), "member_id": current["member_id"],
                    "ecw_multiple_policies": bool(current.get("multiple")), "deposit_protected": bool(current.get("multiple"))}
        if proposed.get("relationship") != "dependent" and all(proposed.get(key) for key in ("given_name", "family_name", "birth_date")):
            chart_demographics.update(proposed, _recovered_ecw_policy=current)
        proposed["_recovered_ecw_policy"] = current
        return await confirm_candidate(proposed, payer, chart_replacement=True)

    async def demographic_eligibility():
        proposed = {**chart_demographics, "member_id": ""}
        confirmed = await confirm_candidate(proposed, payer)
        if not confirmed or confirmed[3].get("outcome") == "retained_receipt_conflict":
            return confirmed
        fresh = payload_of(confirmed[3])
        if (not prebooking.matches_identity(fresh, chart_demographics)
                or not prebooking_requirements.same_payer(fresh, payer)):
            return None
        return chart_demographics, confirmed[1], confirmed[2], confirmed[3]

    async def medicare_surname_inquiry():
        reply = await check(client, details, payer, provider, inquiry_date,
                            check_ids, medicare_surname_only=True)
        if reply.get("outcome") == "retained_receipt_conflict":
            return details, payer, provider, reply
        fresh = payload_of(reply)
        enriched = prebooking.fill_payer_name(fresh, {**details, "given_name": ""})
        if (reply.get("outcome") == "complete" and prebooking_requirements.same_payer(fresh, payer)
                and identity.normalized(enriched["family_name"]) == identity.normalized(details["family_name"])
                and prebooking.evaluate(fresh, enriched, service_date)["status"] == "active_today"):
            return enriched, payer, provider, reply
        return None

    async def read_card_evidence():
        candidate = await prebooking_card_evidence.recover(practice_id, details, payer, service_date)
        if candidate and preserve_identity(prebooking_identity.Resolution("matched", candidate)):
            if failure != "provider_access":
                return await confirm_candidate(dict(details), known_payer)
        return None

    async def discover_policy():
        found = await discover({**trial_details, **{key: value for key, value in details.items() if value != "" and value is not None}}, rendering_npi, api_key, service_date, payer, replacement=True)
        details["_prebooking_discovery_recovery_outcome"] = "candidate" if found else "no_verified_replacement"
        confirmed = await confirm_candidate(*found) if found else None
        if confirmed and confirmed[3].get("outcome") == "retained_receipt_conflict":
            return confirmed
        if confirmed and prebooking.evaluate(payload_of(confirmed[3]), confirmed[0], service_date)["status"] == "active_today":
            confirmed[0]["_prebooking_discovery_recovery_outcome"] = "verified"
            return confirmed
        return None

    async def investigate_alternate_payer():
        execution = prebooking_runtime.current.get()
        budget = min(42, max(8, execution.seconds_left() - 12)) if execution else 42
        alternate = await prebooking_patient_route.recovery_candidate(practice_id, details, payer, api_key,
            rendering_npi, billing_npi, service_date, budget=budget, allow_pattern="79" in codes(payload),
            confirm_birth_date=can_correct and codes(payload) == {"71"})
        if not alternate and owner_id and codes(payload) == {"72"}:
            alternate = await prebooking_member_correction.recover(practice_id, owner_id, details, payer, provider, api_key, service_date)
        if not alternate:
            return None
        candidate, route = alternate
        if prebooking_requirements.same_route(route, payer):
            if not all(candidate.get(field) for field in ("given_name", "family_name")) or not preserve_identity(prebooking_identity.Resolution("matched", prebooking_identity._projection(candidate),
                                                                    retained_payer_identity=True)):
                return None
        details['_prebooking_alternate_recovery_outcome'] = 'candidate'
        result = await confirm_candidate(candidate, route)
        details['_prebooking_alternate_recovery_outcome'] = ('retained_receipt_conflict' if result and result[3].get('outcome') == 'retained_receipt_conflict' else 'matched' if result else 'unconfirmed')
        return await pursue_inactive(result, check_chart=True)

    async def verify_payer_route():
        nonlocal known_payer
        details["_prebooking_route_recovery_outcome"] = "unavailable"
        details["_prebooking_provider_recovery_outcome"] = "unavailable"
        routed = await stedi_payers.search_payer("", [payer["stediId"]], api_key)
        if not routed or not prebooking_requirements.route_contains(routed, payer["stediId"]):
            unsupported_route = await stedi_payers.unsupported_payer(payer["stediId"], api_key)
            if unsupported_route:
                known_payer = unsupported_route
                details["_prebooking_route_recovery_outcome"] = "unsupported"
            return None
        known_payer = routed
        details["_prebooking_route_recovery_outcome"] = "verified"
        npi = billing_npi if stedi_payers.original_medicare_route(routed) else rendering_npi
        if not clinic_store.valid_npi(str(npi or "")):
            details["_prebooking_provider_recovery_outcome"] = "invalid_configuration"
            return None
        if stedi_payers.enrollment_required(routed):
            enrollment = await stedi_payers.eligibility_enrollment(routed["stediId"], npi, api_key)
            details["_prebooking_provider_recovery_outcome"] = "enrolled" if enrollment["status"] == "LIVE" else (
                "unavailable" if enrollment["status"] == "LOOKUP_FAILED" else "enrollment_required")
            if enrollment["status"] != "LIVE":
                return None
        else:
            details["_prebooking_provider_recovery_outcome"] = "configured_no_enrollment_required"
        fields = {}
        tin = str((provider_context or {}).get("tin") or "")
        context_npi = (provider_context or {}).get("billing_npi" if stedi_payers.original_medicare_route(routed) else "rendering_npi")
        if can_correct and codes(payload) & {"15", "41"} and npi == context_npi and re.fullmatch(r"\d{9}", tin):
            fields["tin"] = tin
        if npi != provider.get("npi") or fields:
            return await confirm_candidate(dict(details), routed, provider_fields=fields)
        return None

    diagnostics: dict = {}
    async def read_diagnostics():
        if found := await run_in_threadpool(prebooking_diagnostics.read):
            diagnostics.update(found)
        return None

    can_correct, aaa = correctable(payload), error_facts(payload)
    actions = {}
    if (provider.get("npi") and can_correct and stedi_payers.original_medicare_route(payer)
            and codes(payload) == {"73"}
            and all(row["location"] == "SUBSCRIBER" for row in aaa)):
        actions["medicare_surname_inquiry"] = medicare_surname_inquiry
    can_search = staff_check and clinic_store.valid_npi(str(rendering_npi or ""))
    missing_payer_identity = (response.get("outcome") == "complete" and not commercial.eligibility_errors(payload)
        and prebooking_requirements.member_first(details, payer.get("stediId"))
        and not prebooking.matches_identity(payload, trial_details))
    identity_failure = failure in {"patient_identity", "dependent_identity"}
    route_failure = failure in {"payer_route", "provider_access"}
    ambiguous_failure = failure in {"request_rejected", "incomplete_payer_evidence"} and bool(codes(payload))
    full_identity_search = prebooking_requirements.member_first(details, payer.get("stediId")) or (can_correct and not stedi_payers.original_medicare_route(payer))
    can_recover_identity = (can_search and can_read_clinic_identity and details.get("member_id") and prior_identity is None
                            and (missing_payer_identity or can_correct and (identity_failure or route_failure or ambiguous_failure)))
    if can_search and can_correct and (route_failure or identity_failure or ambiguous_failure) and not stedi_payers.original_medicare_route(payer) and getattr(getattr(client, "settings", None), "mode", None) == "production" and getattr(client, "transport", None) is None:
        actions["investigate_alternate_payer"] = investigate_alternate_payer
    if can_search and can_correct and (route_failure or ambiguous_failure or "15" in codes(payload)):
        actions["verify_payer_route"] = verify_payer_route
    if can_recover_identity:
        actions["search_clinic_identity"] = recover_identity
    if can_search and can_correct and identity_failure and prior_identity is None and not (can_recover_identity and full_identity_search):
        actions["read_card_evidence"] = read_card_evidence
    if (can_search and details.get("member_id") and (trial_coverage == "inactive_today"
            or can_correct and (identity_failure or route_failure or ambiguous_failure)
            or response.get("outcome") == "complete" and not codes(payload))):
        actions["read_ecw_policy"] = recover_chart_policy
    can_discover = can_search and not discovery_used and (trial_coverage == "inactive_today" or
        can_correct and (identity_failure or route_failure or ambiguous_failure) or response.get("outcome") == "complete" and not codes(payload))
    if failure in {"uncertain_submission", "payer_unavailable", "throttled", "provider_access"} and os.getenv("PREBOOKING_DIAGNOSTICS_LOG_GROUP"):
        actions["read_transaction_diagnostics"] = read_diagnostics
    def available():
        if details.get("_prebooking_identity_lookup_conflict"):
            return {}
        if can_discover and (details.get("given_name") or trial_details.get("given_name")) and (details.get("family_name") or trial_details.get("family_name")):
            actions["insurance_discovery"] = discover_policy
        if chart_demographics and details.get("_prebooking_payer_identity_conflict") and not stedi_payers.original_medicare_route(payer):
            actions["demographic_eligibility"] = demographic_eligibility
        if trial_coverage == 'inactive_today' and 'read_ecw_policy' in actions and ('read_ecw_policy', '') not in recovery.scopes:
            return {name: tool for name, tool in actions.items() if name != 'insurance_discovery'}
        if can_recover_identity and identity_resolution is None:
            return {name: tool for name, tool in actions.items() if name != "read_ecw_policy"}
        return actions
    recovery = prebooking_agent.Recovery(max_actions=len(actions) + 3)
    if available():
        on_start()
    def outcomes():
        return {key.removeprefix("_prebooking_"): value for key, value in details.items()
                if key.startswith("_prebooking_") and key.endswith("_recovery_outcome")}

    result = await recovery.run(available, lambda: {
        **prebooking_knowledge.facts(failure, original_medicare=stedi_payers.original_medicare_route(payer)),
        "cause": failure, "aaa": aaa, "transaction_diagnostics": diagnostics,
        "coverage_status": trial_coverage, "routing_hypotheses": prebooking_patient_route.routing_hypotheses(details, payer),
        "medicare_route": stedi_payers.original_medicare_route(payer),
        "identity_resolved": bool(details.get("given_name") and details.get("family_name")),
        "source_results": outcomes(),
    }, report=lambda name, result: {"outcome": "retained_receipt_conflict" if result and result[3].get("outcome") == "retained_receipt_conflict"
        else "matched" if result else "no_usable_result", "source_results": outcomes()})
    from app.insurance import prebooking_stall
    return result or await prebooking_stall.eligibility(
        client, trial_details, payer, provider, response, service_date, inquiry_date, practice_id,
        recovery.attempts, confirm_candidate, can_read_chart=can_read_clinic_identity,
        context=provider_context, check_ids=check_ids, trial_coverage=trial_coverage, stopped=recovery.stop_reason)
