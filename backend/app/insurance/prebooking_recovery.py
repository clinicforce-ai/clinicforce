"""Bounded insurance recovery for one prospective visit."""

from __future__ import annotations

import asyncio
import os
import re
from time import monotonic
from typing import Callable

import httpx
from fastapi.concurrency import run_in_threadpool

from app.insurance import prebooking_runtime, prebooking_transactions, prebooking_transaction_lookup
from app.core import clinic_store
from app.logs.collection_audit import collection_event
from app.insurance import (commercial, identity, prebooking, prebooking_271, prebooking_agent,
                           prebooking_card_evidence, prebooking_diagnostics, prebooking_discovery, prebooking_ecw, prebooking_identity, prebooking_knowledge,
                           prebooking_requirements, stedi_payers)


IDENTITY_CODES = frozenset({"65", "67", "71", "72", "73", "75", "76"})
PROVIDER_CODES = frozenset({"41", "43", "52", "97"})
CONNECTIVITY_CODES = frozenset({"42", "80"})
DATE_CODES = frozenset({"62", "63"})
ROUTING_CODES = frozenset({"79"})

_IDENTITY_WARNINGS = {"request::270::member_id_required", "response::271::placeholder_prefix"}


def payload_of(reply: dict) -> dict:
    payload = reply.get("payload")
    return payload if isinstance(payload, dict) else {}


def codes(payload: dict) -> set[str]:
    return {str(row.get(key)) for row in commercial.eligibility_errors(payload)
            for key in ("code", "errorCode", "industryCode")
            if re.fullmatch(r"\d{2}", str(row.get(key) or ""))}


def warning_actions(payload: dict) -> set[str]:
    actions = set()
    for warning in payload.get("warnings") or []:
        if not isinstance(warning, dict):
            continue
        code = warning.get("code")
        if not isinstance(code, str):
            continue
        if code in _IDENTITY_WARNINGS:
            actions.add("patient_identity")
        elif code == "request::unsupported_field_names":
            paths = re.findall(r"`(/[^\s`]+)`", str(warning.get("description") or ""))
            if any(path.startswith(("/subscriber/", "/dependent", "/provider/", "/encounter/")) for path in paths):
                actions.add("evidence_fields_omitted")
    return actions


def track_check(ids: list[str], reply: dict) -> None:
    check_id = payload_of(reply).get("id")
    if isinstance(check_id, str) and re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", check_id) and check_id not in ids:
        ids.append(check_id)


def _followup(row: dict) -> str:
    return re.sub(r"[^A-Z]", "", str(row.get("followupAction") or row.get("followUpActionCode") or "").upper())


def correctable(payload: dict) -> bool:
    errors = commercial.eligibility_errors(payload)
    return bool(errors) and all(_followup(row) in {"C", "PLEASECORRECTANDRESUBMIT"} for row in errors)


def error_facts(payload: dict) -> list[dict]:
    locations = {"ENVELOPE", "PAYER", "PROVIDER", "SUBSCRIBER", "SUBSCRIBER_BENEFITS", "DEPENDENT", "DEPENDENT_BENEFITS"}
    actions = {"C", "N", "P", "R", "S", "W", "X", "Y", "PLEASECORRECTANDRESUBMIT",
               "RESUBMISSIONNOTALLOWED", "PLEASERESUBMITORIGINALTRANSACTION", "RESUBMISSIONALLOWED"}
    return [{"codes": sorted(codes({"errors": [row]})),
             "location": str(row.get("location")) if str(row.get("location")) in locations else "UNKNOWN",
             "followup": _followup(row) if _followup(row) in actions else "UNKNOWN"}
            for row in commercial.eligibility_errors(payload)[:8]]


def procedure_scope_rejected(reply: dict) -> bool:
    """A route/provider AAA on a CPT inquiry redirects same-category recovery."""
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
                after_credential_refresh: bool = False) -> dict:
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
            reply = await prebooking_transactions.recorded("eligibility", body, lambda: client.check(body),
                retry_number=attempt + 2 if after_credential_refresh else attempt,
                reconcile=lambda reserved_at: prebooking_transaction_lookup.reconcile(client, body, reserved_at=reserved_at,
                    aliases={identifier: identity.normalized(payer["stediId"]) for identifier in prebooking_requirements.route_ids(payer)}))
        except (httpx.HTTPError, ValueError, TypeError):
            reply = {"outcome": "unavailable"}
        track_check(ids, reply)
        payload = payload_of(reply)
        if any(key.startswith("_") for key in payload):
            payload = {key: value for key, value in payload.items() if not key.startswith("_")}
            reply = {**reply, "payload": payload}
        if raw_errors := prebooking_271.rejection_rows(payload):
            # The raw response can prohibit a retry permitted by an incomplete
            # structured projection. Preserve independent rejection evidence.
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
        # A completed, patient/payer-bound reply can omit the JSON provider
        # echo. Bind its original request only when neither raw nor structured
        # evidence identifies another provider. This does not confer participation.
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
        if attempt or not retry or not _retryable(reply):
            return reply
        await asyncio.sleep(0.5)


async def general_check(client, details: dict, payer: dict, rendering_npi: str | None,
                        billing_npi: str | None, api_key: str, inquiry_date: str | None,
                        ids: list[str]) -> tuple[dict, dict]:
    npi = billing_npi if stedi_payers.original_medicare_route(payer) else rendering_npi
    if not clinic_store.valid_npi(str(npi or "")):
        return {}, {"outcome": "unavailable", "message": "ClinicForce has no eligible provider NPI for this payer."}
    try:
        if stedi_payers.enrollment_required(payer) and not await stedi_payers.eligibility_enrolled(
                payer["stediId"], npi, api_key):
            return {}, {"outcome": "unavailable", "message": stedi_payers.enrollment_error(payer)}
    except (httpx.HTTPError, ValueError, TypeError):
        return {}, {"outcome": "unavailable", "message": "Payer enrollment could not be established."}
    provider = {"npi": npi}
    if details.get("remote_pos"):
        provider["prebooking_pos"] = details["remote_pos"]
    return provider, await check(client, details, payer, provider, inquiry_date, ids, retry=True)


async def discover(details: dict, npi: str, api_key: str, service_date: str,
                   payer: dict | None = None, *, replacement: bool = False,
                   named_payer: str | None = None, transport=None) -> tuple[dict, dict] | None:
    if not all(details.get(key) for key in ("given_name", "family_name", "birth_date")):
        return None
    inquiry = {**details, "service_date": service_date,
               "member_id": "" if replacement else details.get("member_id", "")}
    lookup_options = {}
    if named_payer:
        lookup_options.update(named_payer=named_payer, transport=transport)
    try:
        match = await asyncio.wait_for(prebooking_discovery.lookup(inquiry, npi, api_key, **lookup_options), 12)
        if match.get("status") == "pending" and match.get("discovery_id"):
            match = await asyncio.wait_for(prebooking_discovery.lookup(
                {**inquiry, "discovery_id": match["discovery_id"]}, npi, api_key, **lookup_options), 6)
        if match.get("status") != "matched" or not match.get("member_id"):
            return None
        if (payer and payer.get("stediId") == match["payer_id"]
                and identity.normalized(details.get("member_id")) == identity.normalized(match["member_id"])
                and details.get("relationship") == match.get("relationship")
                and all(identity.normalized(details.get(field)) == identity.normalized(match.get(field))
                        for field in ("subscriber_given_name", "subscriber_family_name", "subscriber_birth_date")
                        if details.get("relationship") == "dependent")):
            return None
        routed = await stedi_payers.search_payer("", [match["payer_id"]], api_key, **({"transport": transport} if named_payer else {}))
        if not routed or routed.get("stediId") != match["payer_id"]:
            return None
    except (asyncio.TimeoutError, httpx.HTTPError, ValueError, TypeError, KeyError):
        return None
    return {**details, **{key: match.get(key) or "" for key in (
        "payer_id", "member_id", "subscriber_given_name", "subscriber_family_name")},
        "relationship": "dependent" if match.get("relationship") == "dependent" else "self",
        "subscriber_birth_date": match.get("subscriber_birth_date")}, routed


def normalize_member(details: dict) -> dict:
    """Remove the printed issuer marker without changing the rest of the member ID."""
    member = details.get("member_id") or ""
    corrected = re.fullmatch(r"\(80840\)\s*:?\s*([A-Za-z0-9][A-Za-z0-9-]{1,79})", member)
    return {**details, "member_id": corrected[1]} if corrected else details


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


def failure_kind(reply: dict) -> str:
    payload = payload_of(reply)
    rejected = codes(payload)
    if payload.get("code") == "historical_replay_miss":
        return "historical_replay_miss"
    if reply.get("submission_state") == "unsubmitted":
        return "unsubmitted_request"
    if reply.get("submission_state") == "uncertain":
        return "uncertain_submission"
    if reply.get("outcome") == "payer_mismatch":
        return "payer_route"
    if payload.get("_prebooking_identity_conflict") or "patient_identity" in warning_actions(payload):
        return "patient_identity"
    errors = error_facts(payload)
    if any(row["location"] == "PROVIDER" and set(row["codes"]) & (IDENTITY_CODES | PROVIDER_CODES)
           for row in errors):
        return "provider_access"
    if any(row["location"].startswith("DEPENDENT") and set(row["codes"]) & IDENTITY_CODES for row in errors):
        return "dependent_identity"
    for group, action in ((PROVIDER_CODES, "provider_access"), (ROUTING_CODES, "payer_route"),
                          (DATE_CODES, "visit_date"), (IDENTITY_CODES, "patient_identity"),
                          (CONNECTIVITY_CODES, "payer_unavailable")):
        if rejected & group:
            return action
    return {400: "request_rejected", 401: "provider_access", 403: "provider_access",
            404: "payer_route", 413: "request_rejected", 429: "throttled",
            451: "payer_restricted", 500: "payer_unavailable",
            503: "payer_unavailable", 504: "uncertain_submission"}.get(
                reply.get("http_status"), "uncertain_submission" if reply.get("outcome") == "unavailable"
                else "incomplete_payer_evidence")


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
                  staff_check: bool, on_start: Callable[[], None]):
    """Try valid corrections or an independently bound coverage source once."""
    payload = payload_of(response)
    failure = failure_kind(response)
    attempted = [prebooking.request_body(details, payer, {"npi": ""})]
    chart_demographics = {}

    async def confirm_candidate(candidate_details, candidate_payer, *, chart_replacement=False):
        candidate_details = prebooking_requirements.normalize_member(candidate_details, candidate_payer)
        if prebooking_requirements.missing(candidate_details, candidate_payer) or (
                (candidate_payer.get("transactionSupport") or {}).get("eligibilityCheck") == "NOT_SUPPORTED"):
            return None
        if (stedi_payers.original_medicare_route(candidate_payer) and not origin_ip_chain
                or not prebooking_requirements.date_supported(candidate_payer, today, service_date)):
            return None
        proposed = prebooking.request_body(candidate_details, candidate_payer, {"npi": ""})
        if proposed in attempted:
            return None
        attempted.append(proposed)
        candidate_provider, candidate = await general_check(client, candidate_details,
            candidate_payer, rendering_npi, billing_npi, api_key, inquiry_date, check_ids)
        fresh = payload_of(candidate)
        if candidate.get("outcome") != "complete":
            return None
        if prebooking.evaluate(fresh, prebooking.fill_payer_name(fresh, candidate_details), service_date)["status"] != "active_today":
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

    async def recover_identity():
        if prebooking_requirements.member_first(details, payer.get("stediId")):
            from app.insurance import prebooking_identity_recovery
            resolved = await prebooking_identity_recovery.discover(practice_id, details, payer, service_date)
        else:
            resolved = await prebooking_identity.resolve(practice_id, details, payer, service_date)
        if resolved.outcome == "conflict":
            details["_prebooking_payer_identity_conflict"] = details["_prebooking_identity_lookup_conflict"] = True
            return None
        if not resolved.details:
            return None
        corrected = {**details, **resolved.details}
        if resolved.policy:
            corrected.update(deposit_protected=bool(resolved.policy.get("multiple")),
                             ecw_multiple_policies=bool(resolved.policy.get("multiple")))
        candidate = await confirm_candidate(corrected, payer)
        if candidate and resolved.policy:
            candidate[0]["_recovered_ecw_policy"] = resolved.policy
        return candidate

    async def recover_chart_policy():
        # A current chart ID may differ from the one on the earlier payer
        # record. Establish the old member's identity independently before
        # allowing a demographic lookup without the obsolete member filter.
        resolved = await prebooking_identity.resolve(practice_id, details, payer, service_date)
        if not resolved.retained_payer_identity or not resolved.details:
            return None
        bound = resolved.details
        if any(details.get(field) and identity.normalized(details[field]) != identity.normalized(bound.get(field))
               for field in ("given_name", "family_name")):
            return None
        # A retained receipt can establish a previously verified payer route
        # for the exact clinic insurance label even if the directory no longer
        # lists that label. Its only use here is to select the chart candidate.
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
        confirmed = await confirm_candidate(proposed, payer, chart_replacement=True)
        if confirmed:
            confirmed[0]["_recovered_ecw_policy"] = current
        return confirmed

    async def demographic_eligibility():
        # Two exact member enquiries disagree. A unique chart-bound name/DOB
        # search may establish the correct current policy independently. Only
        # accept the member already corroborated by that chart, never a guessed
        # or contradictory replacement identifier.
        proposed = {**chart_demographics, "member_id": ""}
        confirmed = await confirm_candidate(proposed, payer)
        if not confirmed:
            return None
        fresh = payload_of(confirmed[3])
        if (not prebooking.matches_identity(fresh, chart_demographics)
                or not prebooking_requirements.same_payer(fresh, payer)):
            return None
        return chart_demographics, confirmed[1], confirmed[2], confirmed[3]

    async def medicare_surname_inquiry():
        reply = await check(client, details, payer, provider, inquiry_date,
                            check_ids, medicare_surname_only=True)
        fresh = payload_of(reply)
        enriched = prebooking.fill_payer_name(fresh, {**details, "given_name": ""})
        if (reply.get("outcome") == "complete" and prebooking_requirements.same_payer(fresh, payer)
                and identity.normalized(enriched["family_name"]) == identity.normalized(details["family_name"])
                and prebooking.evaluate(fresh, enriched, service_date)["status"] == "active_today"):
            return enriched, payer, provider, reply
        return None

    async def read_card_evidence():
        candidate = await prebooking_card_evidence.recover(practice_id, details, payer, service_date)
        return await confirm_candidate({**details, **candidate}, payer) if candidate else None

    async def discover_policy():
        found = await discover(trial_details, rendering_npi, api_key, service_date, payer, replacement=True)
        return await confirm_candidate(*found) if found else None

    diagnostics: dict = {}

    async def read_diagnostics():
        if found := await run_in_threadpool(prebooking_diagnostics.read):
            diagnostics.update(found)
        return None

    can_correct = correctable(payload)
    aaa = error_facts(payload)
    actions = {}
    if (provider.get("npi") and can_correct and stedi_payers.original_medicare_route(payer)
            and codes(payload) == {"73"}
            and all(row["location"] == "SUBSCRIBER" for row in aaa)):
        actions["medicare_surname_inquiry"] = medicare_surname_inquiry
    can_search = staff_check and clinic_store.valid_npi(str(rendering_npi or ""))
    missing_payer_identity = (response.get("outcome") == "complete" and not commercial.eligibility_errors(payload)
        and prebooking_requirements.member_first(details, payer.get("stediId"))
        and not prebooking.matches_identity(payload, trial_details))
    if (can_search and provider.get("npi") and can_read_clinic_identity
            and (missing_payer_identity or can_correct and failure in {"patient_identity", "dependent_identity"})):
        actions["search_clinic_identity"] = recover_identity
    if can_search and can_correct and failure in {"patient_identity", "dependent_identity"}:
        actions["read_card_evidence"] = read_card_evidence
    if (can_search and details.get("member_id") and (trial_coverage == "inactive_today"
            or can_correct and failure in {"patient_identity", "dependent_identity", "payer_route"}
            or response.get("outcome") == "complete" and not codes(payload))):
        actions["read_ecw_policy"] = recover_chart_policy
    if (can_search and not discovery_used and trial_details.get("given_name") and trial_details.get("family_name")
            and (trial_coverage == "inactive_today" or
                 can_correct and failure in {"patient_identity", "dependent_identity", "payer_route"} or
                 response.get("outcome") == "complete" and not codes(payload))):
        actions["insurance_discovery"] = discover_policy
    if failure in {"uncertain_submission", "payer_unavailable", "throttled", "provider_access"} and os.getenv("PREBOOKING_DIAGNOSTICS_LOG_GROUP"):
        actions["read_transaction_diagnostics"] = read_diagnostics
    if actions:
        on_start()
    def available():
        if details.get("_prebooking_identity_lookup_conflict"):
            return {}
        if chart_demographics and details.get("_prebooking_payer_identity_conflict") and not stedi_payers.original_medicare_route(payer):
            actions["demographic_eligibility"] = demographic_eligibility
        return actions
    return await prebooking_agent.Recovery(max_actions=len(actions) + 1).run(available, lambda: {
        **prebooking_knowledge.facts(failure, original_medicare=stedi_payers.original_medicare_route(payer)),
        "cause": failure, "aaa": aaa, "transaction_diagnostics": diagnostics,
        "coverage_status": trial_coverage,
        "medicare_route": stedi_payers.original_medicare_route(payer),
        "identity_resolved": bool(details.get("given_name") and details.get("family_name")),
    })
