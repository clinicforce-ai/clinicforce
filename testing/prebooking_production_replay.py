"""Read-only prospective pricing replay of an authorized private evidence manifest.

Run inside an appropriately authorized environment with PostgreSQL read-only
connections. The manifest contains opaque saved-case or Stedi receipt references,
selected service scopes and independently reviewed expected values. Never commit
the private manifest or payer responses. No eligibility submission occurs.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import traceback
import sys
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row

from app.core import clinic_store, object_store, patient_store, staff_store
from app.insurance import commercial, commercial_store, identity, library_pricing, prebooking, prebooking_271, prebooking_cash, stedi, stedi_financial, stedi_payers
from app.api.routers.staff_flow.staff_prebooking_pricing import _estimate_from_payer
from app.insurance import stedi_cob, stedi_discovery
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from testing.prebooking_replay_receipts import canonical_routes, load_case_archives, discovery_provider, same_request as _same_request


def retained_receipts(practice: str, entries: list[dict], receipts: list | None = None) -> tuple[dict, dict, dict]:
    key = stedi_financial.credentials(practice)
    general = None
    service = {}
    procedures = {}
    with httpx.Client(timeout=20) as client:
        for entry in entries:
            root = "https://manager.us.stedi.com/2024-04-01/eligibility-manager/eligibility-checks/" + entry["receipt"]
            response = client.get(root + "/v4/response", headers={"Authorization": key})
            request = client.get(root + "/v4/request", headers={"Authorization": key})
            response.raise_for_status()
            request.raise_for_status()
            returned, asked = response.json()["document"], request.json()["document"]
            if (identity.normalized((returned.get("subscriber") or {}).get("memberId"))
                    != identity.normalized((asked.get("subscriber") or {}).get("memberId"))):
                raise ValueError("Unbound original receipt")
            digest = hashlib.sha256(str(returned.get("x12") or "").encode()).hexdigest()
            if entry.get("raw_sha256") and digest != entry["raw_sha256"]:
                raise ValueError("Original receipt checksum changed")
            if receipts is not None:
                receipts.append((asked, returned))
            scope = entry.get("scope")
            services = (asked.get("encounter") or {}).get("services") or []
            if not any(str(item.get("value")) == scope for item in services):
                raise ValueError("Original inquiry service scope changed")
            if scope == "30":
                general = returned
            elif any(item.get("system") == "STC" and str(item.get("value")) == scope for item in services):
                service[scope] = returned
            else:
                procedures[scope] = returned
    if not general:
        raise ValueError("Original general medical receipt is required")
    return general, service, procedures


def retained_case(practice: str, case_id: str) -> tuple[dict, dict]:
    with psycopg.connect(patient_store._database_url(), row_factory=dict_row) as db:
        row = db.execute("SELECT workflow_json FROM insurance_cases WHERE practice_id=%s AND id=%s",
                         (practice, case_id)).fetchone()
    if not row:
        raise ValueError("Saved case outside practice scope")
    case = json.loads(row["workflow_json"])
    raw = object_store.get_object_bytes(case["previsit_raw_object_key"])
    if hashlib.sha256(raw).hexdigest() != case["previsit_raw_sha256"]:
        raise ValueError("Saved response checksum mismatch")
    return json.loads(raw), {**case["previsit_context"], "_retained_review": case.get("visit_review") or {}, "_retained_raw_key": case["previsit_raw_object_key"],
        "_retained_raw_sha256": case["previsit_raw_sha256"],
        "_retained_transactions": [(stedi_discovery.URL, attempt) for attempt in (case.get("previsit_discovery") or {}).get("attempts", [])]
            + ([(stedi_cob.URL, case["previsit_cob"])] if case.get("previsit_cob") else [])}


class RetainedTransport(httpx.AsyncBaseTransport):
    """Execute actual Stedi methods but replay only original, exactly scoped responses.

    GET directory/enrollment reads are authorized. Every POST is intercepted,
    including COB and discovery. Missing historical replies remain visible.
    """
    def __init__(self, receipts: list[tuple[dict, dict]], other_receipts=()):
        self.receipts = receipts
        self.other_receipts = other_receipts
        self.aliases = {}
        self.used = []
        self.seen = set()

    async def handle_async_request(self, request):
        if request.method == "GET" and str(request.url).startswith(stedi_discovery.URL + "/"):
            replies = [reply for endpoint, _, reply, _ in self.other_receipts if endpoint == stedi_discovery.URL
                       and str(request.url) == endpoint + "/" + str(reply.get("discoveryId"))]
            if replies and all(reply == replies[0] for reply in replies):
                return httpx.Response(200, json=replies[0])
            return httpx.Response(422, json={"code": "historical_replay_miss"})
        if request.method == "GET" and request.url.host.endswith(".stedi.com"):
            async with httpx.AsyncClient() as client:
                response = await client.get(request.url, headers=request.headers)
                return httpx.Response(response.status_code, content=response.content, headers={"Content-Type": response.headers.get("Content-Type", "application/json")})
        if request.method != "POST":
            return httpx.Response(405, json={})
        body = json.loads(request.content)
        services = (body.get("encounter") or {}).get("services") or []
        scopes = [item.get("value") for item in services]
        url = str(request.url)
        kind = "eligibility" if url == stedi.ELIGIBILITY_URL else "coordination_or_discovery"
        matches = ([(200, response) for asked, response in self.receipts if _same_request(asked, body, self.aliases)]
                   if kind == "eligibility" else [(status, response) for endpoint, asked, response, status in self.other_receipts
                                                   if endpoint == url and asked == body])
        # Two conflicting historical replies must not select an arbitrary one.
        reply = matches[0] if matches and all(item == matches[0] for item in matches) else None
        digest = hashlib.sha256(request.content + url.encode()).digest()
        self.used.append({"kind": kind, "scope": scopes, "receipt_available": reply is not None,
                          "match_status": "matched" if reply is not None else "conflicting_receipts" if matches else "scope_not_retained",
                          "repeated": digest in self.seen})
        self.seen.add(digest)
        if reply is not None:
            return httpx.Response(reply[0], json=reply[1])
        return httpx.Response(422, json={"code": "historical_replay_miss", "message": "No matching retained transaction is available for historical replay."})


def original_request(practice: str, payload: dict) -> dict | None:
    """Corroborate a saved receipt against the original Stedi transaction and request."""
    receipt = str(payload.get("id") or "")
    if not re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", receipt) or not payload.get("x12"):
        return None
    root = "https://manager.us.stedi.com/2024-04-01/eligibility-manager/eligibility-checks/" + receipt
    try:
        with httpx.Client(timeout=20, headers={"Authorization": stedi_financial.credentials(practice)}) as client:
            response = client.get(root + "/v4/response")
            request = client.get(root + "/v4/request")
            response.raise_for_status()
            request.raise_for_status()
        returned, asked = response.json()["document"], request.json()["document"]
        if (hashlib.sha256(str(returned.get("x12") or "").encode()).digest() !=
                hashlib.sha256(str(payload["x12"]).encode()).digest()):
            return None
        return asked
    except (httpx.HTTPError, KeyError, ValueError):
        return None


async def run_agent(practice, details, context, payer, provider, payload, day, lines, receipts, other_receipts=()):
    from app.api.routers.staff_flow import staff_prebooking_financial_recovery as recovery
    from app.insurance import prebooking_runtime
    transport = RetainedTransport(receipts, other_receipts)
    key = stedi_financial.credentials(practice)
    client = stedi.Client(stedi.Settings("production", key), transport=transport)
    try:
        directory = await stedi_payers.search_payer(payer["displayName"], [payer["stediId"]], key, transport=transport)
    except (httpx.HTTPError, ValueError):
        directory = None
    if directory:
        payer = directory
    transport.aliases = await canonical_routes(receipts, payer, key, transport)
    class ReplayExecution(prebooking_runtime.Execution):
        async def save_checkpoint(self, snapshot):
            # The production checkpoint payload is reused in memory, without
            # reserving or writing a recovery job in the production database.
            self.checkpoint = snapshot

    class SafeTrace(logging.Handler):
        def emit(self, record):
            try:
                event = json.loads(record.getMessage())
                if event.get("stage") == "financial_evidence" and event.get("event") in {
                        "prebooking_recovery_attempt", "prebooking_document_evidence", "prebooking_document_rule_review",
                        "prebooking_document_catalog", "prebooking_historical_claim_evidence", "prebooking_public_rate_research"}:
                    executed.append({key: event[key] for key in ("event", "source", "outcome", "reason_code", "count", "evidence_digest") if key in event})
            except (ValueError, TypeError):
                pass

    from app.logs.collection_audit import logger
    checkpoint, transactions, unresolved = {}, {}, set()
    executed, proposals, leases = [], [], []
    model_invocations = 0
    handler = SafeTrace()
    logger.addHandler(handler)
    original = payload
    try:
        for attempt in range(1, 5):
            execution = ReplayExecution({"member_identifier_supplied": True, "insurer_supplied": True,
                "selected_service_count": len(lines), "explicit_service_date": True}, budget_seconds=150,
                checkpoint=checkpoint, transaction_receipts=transactions, job_attempt=attempt)
            token = prebooking_runtime.current.set(execution)
            try:
                estimate, evidence, unresolved = await recovery.reprice(_estimate_from_payer, practice_id=practice,
                    details=details, context=context, payer=payer, provider=provider, payload=original,
                    service_date=day, lines=lines, client=client, check_ids=[], unresolved=unresolved,
                    provisional=False, uncertain=False)
            finally:
                prebooking_runtime.current.reset(token)
            checkpoint, transactions = execution.checkpoint, execution.transaction_receipts
            model_invocations += execution.attempts
            proposals.extend(block["toolUse"]["name"] for message in execution.history
                             for block in message.get("content", []) if "toolUse" in block)
            reason = ((estimate or {}).get("benefit_review") or {}).get("stop_reason")
            leases.append({"attempt": attempt, "stop_reason": reason})
            if reason not in {"request_deadline", "tool_budget_exhausted"} or not checkpoint:
                break
        return estimate or {}, evidence, {"model_invocations": model_invocations,
            "retained_inquiry_requests": transport.used, "unresolved_categories": sorted(unresolved),
            "tool_outcomes": ((estimate or {}).get("_financial_recovery") or {}).get("attempts"),
            "agent_choices": proposals, "executed_actions": executed, "leases": leases, "stop_reason": reason}
    finally:
        logger.removeHandler(handler)


def retained_ordered_policy(source: dict, details: dict, day: str) -> dict | None:
    """Retain only exact date-scoped order evidence from the saved chart."""
    from app.insurance.ecw.ecw_fields import _period_contains
    if source.get("active_coverages") != 2 or not source.get("_patient_id"):
        return None
    policies = []
    for row in source.get("coverage_records") or []:
        if row.get("status") != "active" or not _period_contains(row, day):
            continue
        names = {str(name).strip() for name in row.get("payer") or [] if str(name).strip()}
        if len(names) != 1 or not row.get("member_id") or not row.get("id") or str(row.get("order")) not in {"1", "2"}:
            return None
        policies.append({"member_id": row["member_id"], "insurer_text": names.pop(), "order": int(row["order"]),
                         "source": {"coverage_id": row["id"], "_patient_id": source["_patient_id"]}})
    policies.sort(key=lambda row: row["order"])
    if (len(policies) != 2 or [row["order"] for row in policies] != [1, 2]
            or policies[0]["source"]["coverage_id"] != source.get("coverage_id")
            or policies[0]["source"] == policies[1]["source"]
            or identity.normalized(policies[0]["member_id"]) != identity.normalized(details.get("member_id"))):
        return None
    return {**policies[0], "multiple": True, "active_count": 2, "service_date": day, "other_policies": policies[1:]}


def replay(case: dict, practice: str, *, baseline: bool = False, agent: bool = False, live_scope=None) -> dict:
    receipts, original_ask = [], None
    archive_trace, other_receipts = {}, []
    if "saved_case" in case:
        primary, visit = retained_case(practice, case["saved_case"])
        if case.get("_cohort_raw_sha256") and visit.get("_retained_raw_sha256") != case["_cohort_raw_sha256"]:
            return {"status": "cohort_receipt_changed"}
        service, procedures = {}, {}
        if agent and live_scope is None:
            receipts, other_receipts, archive_trace = load_case_archives(practice, visit["_retained_raw_key"],
                case.get("archive_entries"), original_request, visit.get("_retained_transactions", []))
        original = visit.get("result") or {}
        inputs, source = visit.get("inputs") or {}, visit.get("source") or {}
        coverage = original.get("insurance_details") or inputs.get("coverage") or {}
        if not identity.patient_benefits_bound(identity.compare(primary, coverage)):
            # The payer may have corrected the subscriber relationship or name.
            # Require exact patient name, DOB and policy ID before accepting that
            # correction, and verify it against the original submission.
            candidate = {"given_name": coverage.get("patient_first"), "family_name": coverage.get("patient_last"),
                         "birth_date": identity.birth_date(coverage.get("patient_birth_date")), "member_id": coverage.get("member_id")}
            if not all(candidate.values()) or not prebooking.matches_identity(primary, candidate):
                return {"status": "historical_member_binding_unresolved"}
            original_ask = original_request(practice, primary)
            if not original_ask or not prebooking.matches_identity(original_ask, candidate):
                return {"status": "historical_original_request_unavailable"}
        selected = (original.get("price_range") or {}).get("lines") or []
        if not selected:
            review = visit.get("_retained_review") or {}
            selected_ids = set(review.get("selected_ids") or [])
            selected = [{**row, "units": (review.get("confirmed_units") or {}).get(row["id"], row.get("units"))}
                        for row in original.get("codes") or [] if row.get("id") in selected_ids]
            if len(selected) != len(selected_ids) or any(type(row.get("units")) is not int or row["units"] < 1 for row in selected):
                selected = []
        day = inputs["service_date"]
        payer_name = original.get("payer")
        pos = inputs.get("place_of_service")
        if not pos:
            from app.insurance import office_locations
            if office_locations.mapped(practice, source.get("location_id"), day):
                pos = "11"
        rendering = (source.get("rendering_provider") or {}).get("npi")
    else:
        primary, service, procedures = retained_receipts(practice, case["receipts"], receipts)
        selected, day, payer_name, pos = (case[key] for key in ("services", "service_date", "payer", "pos"))
        source = {}
        rendering = (primary.get("provider") or {}).get("npi")
    subscriber = primary.get("subscriber") or {}
    patient = primary.get("dependent") or subscriber
    name = commercial.payer_person(patient)
    details = {"given_name": name.get("firstName"), "family_name": name.get("lastName"),
               "birth_date": identity.birth_date(patient.get("dateOfBirth")),
               "member_id": subscriber.get("memberId"), "reason": "Explicit retained service scope",
               "visit_type": case.get("visit_type", "new"),
               "relationship": "dependent" if primary.get("dependent") else "self",
               "verified_diagnoses": inputs.get("diagnoses", []) if "saved_case" in case else []}
    if "saved_case" in case:
        if source.get("_patient_id"):
            details["_retained_chart_ids"] = [source["_patient_id"]]
        details["_retained_payer_labels"] = [payer_name] if payer_name else []
    if primary.get("dependent"):
        policyholder = commercial.payer_person(subscriber)
        details.update(subscriber_given_name=policyholder.get("firstName"),
                       subscriber_family_name=policyholder.get("lastName"),
                       subscriber_birth_date=identity.birth_date(subscriber.get("dateOfBirth")))

    if not all(details.get(field) for field in ("given_name", "family_name", "birth_date", "member_id")):
        return {"status": "historical_identity_unresolved"}
    if live_scope is not None:
        # Fresh checks use the saved encounter for identity and intended scope only.
        # The caller must establish the current provider context and obtain a new
        # member-bound reply. No historical financial terms leave this branch.
        return live_scope(details, rendering, source, pos, selected, day,
                          {"stediId": primary.get("payerId"), "displayName": payer_name}, primary.get("id"))
    if "saved_case" in case:
        # The booked encounter captured active, date-scoped chart coverages.
        # Preserve the same coordination warning that the prospective eCW
        # policy lookup would provide. A retained primary 271 cannot clear it.
        active_count = source.get("active_coverages")
        if type(active_count) is int and active_count > 1:
            details["ecw_multiple_policies"] = details["deposit_protected"] = True
            if ordered := retained_ordered_policy(source, details, day):
                details["_prebooking_ecw_policy"] = ordered
    npi = (primary.get("provider") or {}).get("npi")
    scope_recovery = "exact_configured_context"
    if "saved_case" in case and not npi:
        candidates = prebooking_271.raw_provider_npis(primary) & {rendering, (source.get("billing_provider") or {}).get("npi")}
        if len(candidates) == 1 and prebooking_271._raw_rows(primary, details, next(iter(candidates))):
            npi = next(iter(candidates))
            primary = {**primary, "provider": {**(primary.get("provider") or {}), "npi": npi}}
            scope_recovery = "raw_provider_verified"
    from app.insurance import prebooking_aetna_snapshot, prebooking_variable_copay
    snapshot_scope = "saved_case" in case and prebooking_aetna_snapshot.needs_retained_request(practice, payer_name, selected, pos, primary, day)
    if "saved_case" in case and (not npi or agent or snapshot_scope or prebooking_variable_copay.needs_proof(primary)):
        original_ask = original_ask or original_request(practice, primary)
        if original_ask:
            if not any(asked == original_ask and response.get("x12") == primary.get("x12") for asked, response in receipts):
                receipts.append((original_ask, primary))
        if not npi and original_ask and prebooking.matches_identity(original_ask, details):
            npi = (original_ask.get("provider") or {}).get("npi")
            if npi in {rendering, (source.get("billing_provider") or {}).get("npi")}:
                primary = {**primary, "provider": {**(primary.get("provider") or {}), "npi": npi}}
                scope_recovery = "original_request_verified"
            else:
                npi = None
    if "saved_case" in case and not npi:
        discovered_npi = discovery_provider(primary, other_receipts, inputs, source, details, day)
        if discovered_npi:
            npi = discovered_npi
            primary = {**primary, "provider": {"npi": npi}}
            scope_recovery = "original_discovery_request_verified"
    contexts = [row for row in commercial_store.list_networks(practice)
                if row.get("status") == "verified" and row.get("rendering_npi") == rendering
                and row.get("place_of_service") == pos
                and (not source.get("location_id") or row.get("location_id") == source["location_id"])]
    unique = {(row.get("billing_npi"), row.get("location_id"), row.get("tin")): row for row in contexts}
    if not selected:
        return {"status": "historical_service_scope_unresolved", **archive_trace}
    if len(unique) == 1 and npi:
        context = next(iter(unique.values()))
    elif source and npi and pos and source.get("location_id"):
        billing = source.get("billing_provider") or {}
        # The archived encounter provides the actual setting. Validate the practice
        # billing/rendering pair against RDS, then use its original POS/location
        # so current provider participation and allowances are independently checked.
        matching = [row for row in commercial_store.list_networks(practice)
                    if row.get("status") == "verified" and row.get("rendering_npi") == rendering
                    and (not billing.get("npi") or row.get("billing_npi") == billing["npi"])
                    and (not billing.get("tin") or str(row.get("tin") or "").replace("-", "") == str(billing["tin"]).replace("-", ""))
                    and npi in {rendering, row.get("billing_npi")} and row.get("tin")]
        practices = {(row["billing_npi"], row["tin"]) for row in matching}
        if len(practices) != 1 or billing.get("tin_conflict"):
            return {"status": "historical_provider_scope_unresolved", **archive_trace}
        billing_npi, tin = next(iter(practices))
        context = {"rendering_npi": rendering, "billing_npi": billing_npi, "tin": tin,
                   "location_id": source["location_id"], "place_of_service": pos}
        scope_recovery = "verified_historical_encounter_context"
    else:
        return {"status": "historical_provider_scope_unresolved", **archive_trace}
    primary = asyncio.run(prebooking_variable_copay.bind_retained_request(primary, original_ask, details, rendering, day, payer_name, stedi_financial.credentials(practice))) if original_ask and prebooking_variable_copay.needs_proof(primary) else primary
    payload = prebooking_271.recover(primary, details, npi) or dict(primary)
    payload["_service_payloads"] = {scope: prebooking_271.recover(item, details, npi) or item
                                    for scope, item in service.items()}
    if case.get("verified_public_plan") and not baseline and not agent:
        # Independent historical source for calculation evaluation, never a
        # runtime default or a patient-specific production rule.
        from app.insurance import prebooking_public_plans
        payload["_prebooking_plan_research"] = prebooking_public_plans.research(
            case["verified_public_plan"], day[:4], payer_name, "all")
    lines = [{"code": row["code"], "id": f"{row['code']}:{index}", "units": row["units"],
              "modifiers": row.get("modifiers") or []} for index, row in enumerate(selected)]
    payer = {"stediId": primary["payerId"], "displayName": payer_name}
    if snapshot_scope and original_ask:
        details["_prebooking_aetna_office_scope"] = True
        aliases = asyncio.run(canonical_routes([(original_ask, primary)], payer, stedi_financial.credentials(practice), RetainedTransport([])))
        payload = prebooking_aetna_snapshot.bind_retained_request(payload, original_ask, details, payer, npi, day, aliases)
    provider = {"npi": npi, "roles": (source.get("rendering_provider") or {}).get("roles") or case.get("specialties", [])}
    trace = {}
    if agent:
        result, payload, trace = asyncio.run(run_agent(practice, details, context, payer, provider, payload,
                                                        day, lines, receipts, other_receipts))
    else:
        result = _estimate_from_payer(practice, details, context, payer, provider, payload, day, lines)
    pricing_evidence = [{"code": row.get("code"), "allowed_cents": row.get("allowed_cents"),
        "oop_balance_scope": (row.get("benefits") or {}).get("oop_balance_scope"),
        "oop_by_tier": {tier: {level: {key: balance.get(key) for key in ("annual_cents", "remaining_cents", "conflict")}
                               for level, balance in levels.items()}
                        for tier, levels in (((row.get("benefits") or {}).get("accumulator_evidence") or {}).get("oop") or {}).items()},
        "issue_count": len(row.get("issues") or []),
        "rate_basis": row.get("allowed_basis"), "rate_status": (row.get("rate_resolution") or {}).get("status"),
        "terms": {key: (row.get("benefits") or {}).get(key) for key in (
            "active", "coverage_level", "service_date_matches", "deductible_applies",
            "deductible_remaining_cents", "oop_remaining_cents", "copay_cents", "coinsurance_percent")},
        "calculation": {key: (row.get("calculation") or {}).get(key) for key in (
            "patient_cents", "plan_cents", "charged_deductible_cents", "charged_copay_cents", "charged_coinsurance_cents")}}
        for row in ((result.get("_pricing_scope") or {}).get("priced_rows") or {}).values()]
    protection_evidence_count = len(((result.get("_pricing_scope") or {}).get("benefits") or {}).get("qmb_evidence_ids") or [])
    if (payload.get("_prebooking_medicare_protection") or {}).get("status") == "qmb":
        protection_evidence_count += len(payload["_prebooking_medicare_protection"].get("evidence_ids") or [])
    result = prebooking_cash.finalize({**result, "payer": payer_name,
        "coverage": prebooking.evaluate(payload if snapshot_scope else primary, details, day),
        "patient_registration": prebooking.registration_details(primary, details),
        "check_ids": [entry["receipt"] for entry in case.get("receipts", [])]}, practice,
        {"stediId": primary["payerId"], "displayName": payer_name}, day, lines, payload)
    liability = result.get("patient_min_cents")
    if (result.get("collection") or {}).get("basis") == "invariant_service_share":
        liability = result["collection"].get("estimated_patient_responsibility_cents")
    amount = (result.get("collection") or {}).get("amount_cents")
    return {"status": ("conditional_diagnosis" if "diagnosis_applicability" in (result.get("financial_gaps") or [])
                       else "conditional_reference" if "payer_allowance" in (result.get("financial_gaps") or [])
                       else "calculated") if type(liability) is int else "unresolved",
            "liability_cents": liability, "collection_cents": amount,
            "estimate_status": result.get("estimate_status"), "collection_basis": (result.get("collection") or {}).get("basis"),
            "collection_decision": (result.get("collection") or {}).get("decision"),
            "qmb_protected": result.get("qmb_protected") is True,
            "protection_evidence_count": protection_evidence_count,
            "network": result.get("network_status"), "gaps": result.get("financial_gaps"), "scope_recovery": scope_recovery,
            "pricing_evidence": pricing_evidence, **archive_trace, **trace,
            "expected_liability_matches": liability == case["expected_liability_cents"]
                if "expected_liability_cents" in case else None,
            "expected_collection_matches": amount == case["expected_collection_cents"]
                if "expected_collection_cents" in case else None}


def consecutive_cohort(practice: str, before: str, limit: int) -> tuple[list[dict], str]:
    """Select the latest distinct retained-and-selected visits without outcome filtering."""
    with psycopg.connect(patient_store._database_url(), row_factory=dict_row) as db:
        records = db.execute("SELECT id,workflow_json FROM insurance_cases WHERE practice_id=%s AND created_at<=%s "
                             "ORDER BY created_at DESC,id DESC", (practice, before)).fetchall()
    seen, candidates = set(), []
    for record in records:
        case = json.loads(record["workflow_json"])
        context = case.get("previsit_context") or {}
        inputs, source = context.get("inputs") or {}, context.get("source") or {}
        day = inputs.get("service_date")
        appointment = source.get("appointment_id") or inputs.get("appointment_id")
        if not day or not appointment or (day, appointment) in seen:
            continue
        seen.add((day, appointment))
        price = (context.get("result") or {}).get("price_range") or {}
        selected = (price.get("mode") == "services" and bool(price.get("lines"))
                    or bool((case.get("visit_review") or {}).get("selected_ids")))
        if selected and case.get("previsit_raw_object_key") and case.get("previsit_raw_sha256"):
            candidates.append((day, str(appointment), record["id"], case["previsit_raw_sha256"]))
    candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)
    candidates = candidates[:limit]
    fingerprint = hashlib.sha256(json.dumps([(row[2], row[3]) for row in candidates]).encode()).hexdigest()
    return [{"saved_case": row[2], "_cohort_raw_sha256": row[3]} for row in candidates], fingerprint


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--baseline", action="store_true", help="Reproduce original pricing without candidate public-plan evidence")
    parser.add_argument("--agent", action="store_true", help="Run native Bedrock recovery against retained receipts")
    parser.add_argument("--case-index", type=int, action="append", help="Limit replay to selected manifest entries")
    parser.add_argument("--consecutive-before", help="Select consecutive retained, selected visits at a fixed saved-case cutoff")
    parser.add_argument("--cohort-limit", type=int, default=100)
    args = parser.parse_args()
    os.environ["PGOPTIONS"] = "-c default_transaction_read_only=on -c statement_timeout=10000"
    # Existing production schema and compiled document projections only.
    patient_store._schema_initialized = staff_store._schema_initialized = clinic_store._schema_initialized = True
    staff_store._bootstrap_initialized = True
    library_pricing.prepare = staff_store.list_library
    manifest = json.loads(args.manifest.read_text())
    if args.consecutive_before:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", args.consecutive_before) or not 1 <= args.cohort_limit <= 1000:
            parser.error("Supply an ISO timestamp and cohort limit between 1 and 1000.")
        manifest["cases"], digest = consecutive_cohort(manifest["practice_id"], args.consecutive_before, args.cohort_limit)
        print(json.dumps({"cohort_size": len(manifest["cases"]), "cohort_digest": digest}), flush=True)
    for index, case in enumerate(manifest["cases"]):
        if args.case_index is not None and index not in args.case_index:
            continue
        try:
            result = replay(case, manifest["practice_id"], baseline=args.baseline, agent=args.agent)
        except Exception as error:
            result = {"status": "source_error", "error_type": type(error).__name__,
                      "error_site": [(Path(frame.filename).name, frame.lineno, frame.name)
                                     for frame in traceback.extract_tb(error.__traceback__)][-4:]}
        print(json.dumps({"case_index": index, **result}), flush=True)


if __name__ == "__main__":
    main()
