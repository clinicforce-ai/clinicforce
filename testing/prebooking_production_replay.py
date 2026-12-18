"""Read-only prospective pricing replay of an authorized private evidence manifest.

Run inside an appropriately authorized environment with PostgreSQL read-only
connections. The manifest contains opaque saved-case or Stedi receipt references,
selected service scopes and independently reviewed expected values. Never commit
the private manifest or payer responses. No eligibility submission occurs.
"""
from __future__ import annotations

import argparse
import asyncio
from unittest.mock import AsyncMock, patch
import hashlib
import json
import os
import traceback
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row

from app.core import clinic_store, object_store, patient_store, staff_store
from app.insurance import commercial, commercial_store, identity, library_pricing, prebooking, prebooking_271, prebooking_cash, stedi_financial
from app.api.routers.staff_flow.staff_prebooking_pricing import _estimate_from_payer


def retained_receipts(practice: str, entries: list[dict]) -> tuple[dict, dict, dict]:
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
    return json.loads(raw), case["previsit_context"]


async def run_agent(practice, details, context, payer, provider, payload, day, lines, service, procedures):
    from app.api.routers.staff_flow import staff_prebooking_financial_recovery as recovery
    from app.insurance import prebooking_runtime
    used = []
    async def read_existing(client, details, payer, provider, inquiry_day, checks, category, **kwargs):
        code = (kwargs.get("procedure") or {}).get("code")
        response = procedures.get(code) if code else service.get(category)
        used.append({"scope": code or category, "receipt_available": bool(response)})
        return {"outcome": "complete", "payload": response} if response else {"outcome": "unavailable"}
    execution = prebooking_runtime.Execution({"member_identifier_supplied": True, "insurer_supplied": True,
        "selected_service_count": len(lines), "explicit_service_date": True}, budget_seconds=150)
    token = prebooking_runtime.current.set(execution)
    try:
        # Replay only definitive retained replies. A missing historical scope
        # is an evaluation limitation, never a new paid transaction.
        with patch.object(recovery.prebooking_recovery, "check", read_existing), \
             patch.object(recovery.prebooking_coordination, "check", AsyncMock(return_value=None)), \
             patch.object(recovery.prebooking_secondary, "verify", AsyncMock(return_value=None)):
            estimate, evidence, unresolved = await recovery.reprice(_estimate_from_payer, practice_id=practice,
                details=details, context=context, payer=payer, provider=provider, payload=payload,
                service_date=day, lines=lines, client=None, check_ids=[], unresolved=set(),
                provisional=False, uncertain=False)
        return estimate or {}, evidence, {"model_invocations": execution.attempts,
            "retained_inquiry_requests": used, "unresolved_categories": sorted(unresolved),
            "tool_outcomes": ((estimate or {}).get("_financial_recovery") or {}).get("attempts"),
            "agent_choices": [block["toolUse"]["name"] for message in execution.history
                              for block in message.get("content", []) if "toolUse" in block],
            "stop_reason": ((estimate or {}).get("benefit_review") or {}).get("stop_reason")}
    finally:
        prebooking_runtime.current.reset(token)


def replay(case: dict, practice: str, *, baseline: bool = False, agent: bool = False) -> dict:
    if "saved_case" in case:
        primary, visit = retained_case(practice, case["saved_case"])
        service, procedures = {}, {}
        original = visit.get("result") or {}
        inputs, source = visit.get("inputs") or {}, visit.get("source") or {}
        coverage = original.get("insurance_details") or inputs.get("coverage") or {}
        if not identity.patient_benefits_bound(identity.compare(primary, coverage)):
            return {"status": "historical_member_binding_unresolved"}
        selected = (original.get("price_range") or {}).get("lines") or []
        day = inputs["service_date"]
        payer_name = original.get("payer")
        pos = inputs.get("place_of_service") or "11"
        rendering = (source.get("rendering_provider") or {}).get("npi")
    else:
        primary, service, procedures = retained_receipts(practice, case["receipts"])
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
               "relationship": "dependent" if primary.get("dependent") else "self"}
    if primary.get("dependent"):
        policyholder = commercial.payer_person(subscriber)
        details.update(subscriber_given_name=policyholder.get("firstName"),
                       subscriber_family_name=policyholder.get("lastName"),
                       subscriber_birth_date=identity.birth_date(subscriber.get("dateOfBirth")))

    if not all(details.get(field) for field in ("given_name", "family_name", "birth_date", "member_id")):
        return {"status": "historical_identity_unresolved"}
    npi = (primary.get("provider") or {}).get("npi")
    contexts = [row for row in commercial_store.list_networks(practice)
                if row.get("status") == "verified" and row.get("rendering_npi") == rendering
                and row.get("place_of_service") == pos
                and (not source.get("location_id") or row.get("location_id") == source["location_id"])]
    unique = {(row.get("billing_npi"), row.get("location_id"), row.get("tin")): row for row in contexts}
    if len(unique) != 1 or not npi or not selected:
        return {"status": "historical_provider_scope_unresolved"}
    context = next(iter(unique.values()))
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
    provider = {"npi": npi, "roles": (source.get("rendering_provider") or {}).get("roles") or case.get("specialties", [])}
    trace = {}
    if agent:
        result, payload, trace = asyncio.run(run_agent(practice, details, context, payer, provider, payload,
                                                        day, lines, service, procedures))
    else:
        result = _estimate_from_payer(practice, details, context, payer, provider, payload, day, lines)
    pricing_evidence = [{"code": row.get("code"), "allowed_cents": row.get("allowed_cents"),
        "rate_basis": row.get("allowed_basis"), "rate_status": (row.get("rate_resolution") or {}).get("status"),
        "terms": {key: (row.get("benefits") or {}).get(key) for key in (
            "active", "coverage_level", "service_date_matches", "deductible_applies",
            "deductible_remaining_cents", "oop_remaining_cents", "copay_cents", "coinsurance_percent")},
        "calculation": {key: (row.get("calculation") or {}).get(key) for key in (
            "patient_cents", "plan_cents", "charged_deductible_cents", "charged_copay_cents", "charged_coinsurance_cents")}}
        for row in ((result.get("_pricing_scope") or {}).get("priced_rows") or {}).values()]
    result = prebooking_cash.finalize({**result, "payer": payer_name,
        "coverage": prebooking.evaluate(primary, details, day),
        "check_ids": [entry["receipt"] for entry in case.get("receipts", [])]}, practice,
        {"stediId": primary["payerId"], "displayName": payer_name}, day, lines, payload)
    liability = result.get("patient_min_cents")
    amount = (result.get("collection") or {}).get("amount_cents")
    return {"status": "calculated" if type(liability) is int else "unresolved",
            "liability_cents": liability, "collection_cents": amount,
            "network": result.get("network_status"), "gaps": result.get("financial_gaps"),
            "pricing_evidence": pricing_evidence, **trace,
            "expected_liability_matches": liability == case["expected_liability_cents"]
                if "expected_liability_cents" in case else None,
            "expected_collection_matches": amount == case["expected_collection_cents"]
                if "expected_collection_cents" in case else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--baseline", action="store_true", help="Reproduce original pricing without candidate public-plan evidence")
    parser.add_argument("--agent", action="store_true", help="Run native Bedrock recovery against retained receipts")
    parser.add_argument("--case-index", type=int, action="append", help="Limit replay to selected manifest entries")
    args = parser.parse_args()
    os.environ["PGOPTIONS"] = "-c default_transaction_read_only=on -c statement_timeout=10000"
    # Existing production schema and compiled document projections only.
    patient_store._schema_initialized = staff_store._schema_initialized = clinic_store._schema_initialized = True
    staff_store._bootstrap_initialized = True
    library_pricing.prepare = staff_store.list_library
    manifest = json.loads(args.manifest.read_text())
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
