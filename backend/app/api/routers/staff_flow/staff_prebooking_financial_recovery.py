"""Recover scoped payer evidence and rerun the existing previsit calculator."""
from __future__ import annotations

import hashlib
import json
import os
from typing import Callable

import httpx
from psycopg import Error as DatabaseError

from fastapi.concurrency import run_in_threadpool

from app.api.routers.staff_flow import prebooking_progress
from app.insurance import (commercial, prebooking, prebooking_271, prebooking_agent, prebooking_benefit_review, prebooking_coordination, prebooking_diagnostics, prebooking_ecw, prebooking_knowledge, prebooking_library, prebooking_secondary,
                           prebooking_recovery, prebooking_runtime, stedi_payers, visit_estimate)
from app.insurance import prebooking_evidence, prebooking_plan_identity, prebooking_public_plans
from app.insurance.prebooking_document_recovery import DocumentRecovery
from app.logs.collection_audit import collection_event
from app.insurance.stedi_benefits.fields import _procedure, _stedi_entries

_PARSE_ERRORS = (ValueError, TypeError, KeyError, AttributeError, IndexError, ArithmeticError)
_PAYER_GAPS = {"plan_product", "provider_network", "cost_sharing", "deductible", "out_of_pocket",
               "payer_allowance", "service_coverage", "payer_requirements", "secondary_coverage",
               "billing_protection", "calculation_evidence"}

async def reprice(calculate: Callable, *, practice_id: str, details: dict, context: dict | None,
                  payer: dict, provider: dict, payload: dict, service_date: str, lines: list[dict],
                  client, check_ids: list[str], unresolved: set, provisional: bool,
                  uncertain: bool, inquiry_date: str | None = None, ecw_policy: dict | None = None, portal: bool = False) -> tuple[dict | None, dict, set]:
    async def price(evidence: dict) -> dict | None:
        prebooking_progress.publish("calculating_collection")
        try:
            return await run_in_threadpool(calculate, practice_id, details, context, payer,
                                           provider, evidence, service_date, lines)
        except (DatabaseError, *_PARSE_ERRORS):
            return None

    execution = prebooking_runtime.current.get()
    saved = execution.checkpoint if execution else {}
    binding = prebooking_evidence.checkpoint_binding(practice_id, details, context, payer, provider, service_date, lines, payload)
    prior = saved.get("evidence")
    if prebooking_evidence.checkpoint_matches(saved, binding, payload):
        payload = prior
        check_ids.extend(receipt for receipt in saved.get("check_ids", []) if receipt not in check_ids)
        uncertain = uncertain or saved.get("uncertain", False)
    else:
        saved = {}
    registered = saved.get("registered") or ecw_policy or {}
    prebooking_ecw.update_policy_multiplicity(details, registered)
    current, evidence = await prebooking_runtime.required("calculate_collection", lambda: price(payload)), payload
    coordination, secondary_contact = saved.get("coordination") or {}, saved.get("secondary_contact")
    if provisional:
        return current, evidence, unresolved
    recovered_categories: set[str | None] = set(saved.get("recovered_categories", []))
    diagnostic_facts: dict = {}
    coordination_checked = bool(saved.get("coordination_checked"))
    cpt_attempts = set(saved.get("cpt_attempts", []))
    category_attempts = set(saved.get("category_attempts", []))
    plan_identity = saved.get("plan_identity") or prebooking_plan_identity.from_payer(payload)
    received_signatures = {prebooking_evidence.signature(source) for source in
                           [payload, *(payload.get("_service_payloads") or {}).values()]}
    generic_categories = set(saved.get("generic_categories", []))
    documents = DocumentRecovery(practice_id, payer, payload, service_date)
    documents.restore(saved.get("documents") or {})
    research_topics_attempted = set(saved.get("research_topics_attempted", []))

    def argument(name, default=None):
        execution = prebooking_runtime.current.get()
        return execution.arguments.get(name, default) if execution else default

    def observe_reply(reply, tool):
        nonlocal evidence
        fresh = prebooking_recovery.payload_of(reply)
        if not fresh or reply.get("outcome") != "complete":
            return False
        if not prebooking_evidence.bound_service_reply(payload, fresh, details, payer, provider["npi"]):
            collection_event("prebooking_evidence_received", stage="financial_evidence", source=tool,
                             outcome="rejected", reason_code="member_plan_provider_unbound")
            return False
        if prebooking_secondary.medicare_member_identifier(fresh, details):
            evidence = {**evidence, "_prebooking_protection_payload": fresh}
        digest = prebooking_evidence.signature(fresh)
        equivalent = digest in received_signatures
        received_signatures.add(digest)
        collection_event("prebooking_evidence_received", stage="financial_evidence", source=tool,
                         outcome="equivalent_response" if equivalent else "new_evidence",
                         evidence_digest=digest)
        return equivalent

    def gaps_now() -> set:
        gaps = set((current or {}).get("financial_gaps") or [])
        if current is None:
            gaps.add("calculation_evidence")
        if unresolved - recovered_categories:
            gaps.add("service_coverage")
        return gaps

    def complete() -> dict | None:
        if current and (current.get("collection") or {}).get("amount_cents") is not None and not (unresolved - recovered_categories):
            return current
        return None

    def review():
        return prebooking_benefit_review.completeness(current)
    def stop():
        findings = review()
        if (complete() and not gaps_now() and not findings["missing_fields"]
                and not findings["conflicting_accumulators"]):
            return "benefits_reconciled"
        return None

    async def inspect_raw():
        nonlocal current, evidence
        primary = prebooking_271.recover(evidence, details, provider["npi"])
        prior_services = evidence.get("_service_payloads") or {}
        services = {category: recovered for category, source in prior_services.items()
                    if (recovered := prebooking_271.recover(source, details, provider["npi"]))}
        if primary is None and not services:
            return None
        candidate = {**(primary or evidence), "_service_payloads": {**prior_services, **services}}
        result = await price(candidate)
        if result is not None:
            current, evidence = result, candidate
            return complete()
        return None

    async def targeted_check():
        nonlocal current, evidence, uncertain
        gaps = gaps_now()
        # An uncertain submission stops additional payer traffic in this request.
        pos = (context or {}).get("place_of_service")
        if not pos:
            return None
        candidate = dict(evidence.get("_procedure_payloads") or {})
        attempted_categories = set()
        requested = argument("line")
        for line in sorted(lines, key=lambda row: row["id"] != requested):
            category = visit_estimate.service_type(line["code"], {})
            if line["id"] not in pending_lines():
                continue
            if unresolved and category not in unresolved and not (gaps - {"service_coverage"}):
                continue
            cpt_attempts.add(line["id"])
            reply = await prebooking_recovery.check(client, details, payer, provider, inquiry_date or service_date,
                check_ids, category or "30", procedure=line, pos=pos)
            if prebooking_recovery.failure_kind(reply) == "uncertain_submission":
                uncertain = True
                break
            equivalent = observe_reply(reply, "targeted_service_inquiry")
            bound = prebooking_evidence.bind_cpt(reply, evidence, details, payer, provider["npi"], service_date, line, pos)
            if not bound and prebooking_recovery.procedure_scope_rejected(reply):
                generic_categories.add(category or "30")
                diagnostics["procedure_inquiries"] = "payer_rejects_procedure_scope"
            elif equivalent and not bound and not any(_procedure(row) for row in _stedi_entries(prebooking_recovery.payload_of(reply) or {})):
                generic_categories.add(category or "30")
                diagnostics["procedure_inquiries"] = "payer_returns_generic_benefits"
            diagnostics["last_cpt_result"] = "procedure_bound" if bound else "no_exact_procedure_rows"
            if bound:
                candidate[line["id"]] = bound
                attempted_categories.add(category)
            elif category and not equivalent:
                source = prebooking_recovery.payload_of(reply)
                if (reply.get("outcome") == "complete" and prebooking_evidence.bound_service_reply(evidence, source, details, payer, provider["npi"])
                        and prebooking.confirmed_service_category(source, category, service_date, lines, provider, context, explicit_date=bool(inquiry_date))):
                    services = evidence.get("_service_payloads") or {}
                    evidence = {**evidence, "_service_payloads": {**services, category: prebooking_evidence.merge_category_evidence(services.get(category), source, category, recover_cost_sharing="cost_sharing" in gaps)}}
                    current = await price(evidence) or current
            break  # Recalculate after this scoped inquiry before choosing another line.
        if candidate:
            revised = {**evidence, "_procedure_payloads": candidate}
            result = await price(revised)
            if result is not None:
                current, evidence = result, revised
                recovered_categories.update(category for category in attempted_categories
                    if all(line["id"] in candidate for line in lines
                           if visit_estimate.service_type(line["code"], {}) == category))
                if ((result.get("collection") or {}).get("amount_cents") is not None
                        and not (unresolved - recovered_categories)):
                    return result
        return None

    async def targeted_category():
        nonlocal current, evidence, uncertain
        pending = pending_categories()
        if not pending:
            return None
        requested = argument("category")
        category = requested if requested in pending else pending[0]
        category_attempts.add(category)
        reply = await prebooking_recovery.check(client, details, payer, provider,
            inquiry_date, check_ids, category, retry=True)
        if prebooking_recovery.failure_kind(reply) == "uncertain_submission":
            uncertain = True
            return None
        source = prebooking_recovery.payload_of(reply)
        observe_reply(reply, "targeted_category_inquiry")
        if (reply.get("outcome") != "complete" or not prebooking_evidence.bound_service_reply(evidence, source, details, payer, provider["npi"])
                or not prebooking.confirmed_service_category(source, category, service_date, lines, provider, context, explicit_date=bool(inquiry_date))):
            return None
        services = evidence.get("_service_payloads") or {}
        procedures = dict(evidence.get("_procedure_payloads") or {})
        for line in lines:
            if category in prebooking_evidence.inquiry_categories(line, (context or {}).get("place_of_service")) and (bound := prebooking_evidence.bind_cpt(reply, evidence, details, payer, provider["npi"], service_date, line, (context or {}).get("place_of_service"))):
                procedures[line["id"]] = bound
        candidate = {**evidence, "_service_payloads": {**services, category: source}, "_procedure_payloads": procedures}
        revised = await price(candidate)
        if revised is not None:
            current, evidence = revised, candidate
            recovered_categories.add(category)
            if all(line["id"] in procedures for line in lines if visit_estimate.service_type(line["code"], {}) is None):
                recovered_categories.add(None)
            return complete()
        return None

    async def retry_calculation():
        nonlocal current
        result = await price(evidence)
        if result is not None:
            current = result
        return complete()

    diagnostics: dict = saved.get("diagnostics") or {}

    async def check_coordination():
        nonlocal coordination_checked
        if coordination_checked:
            return None
        coordination_checked = True
        if found := await prebooking_coordination.check(client, evidence, details, payer, context or {}, service_date):
            coordination.update(found)
            diagnostics["coordination_status"] = found["status"]
        return None

    async def verify_secondary():
        prebooking_progress.publish("checking_secondary_coverage")
        nonlocal current, evidence, registered, secondary_contact
        if not registered and not portal:
            registered = await prebooking_ecw.policy(practice_id, details, service_date) or {}
        if not coordination and (payer.get("transactionSupport") or {}).get("coordinationOfBenefits") == "SUPPORTED":
            await check_coordination()
        try:
            found = await prebooking_secondary.verify(client, payer, evidence, details, provider,
                registered, coordination, service_date, inquiry_date, context or {}, lines, check_ids)
        except (httpx.HTTPError, *_PARSE_ERRORS):
            diagnostics["secondary_status"] = "secondary_source_error"
            return None
        if found is None:
            return None
        diagnostics["secondary_status"] = found["status"]
        if found.get("payer"):
            secondary_contact = {"payer": found["payer"], "payload": found["payer_payload"]}
        if not found.get("mode"):
            return None
        candidate = {**evidence, "_verified_coordination": {key: value for key, value in found.items()
                    if key not in {"payer", "payer_payload"}}}
        result = await price(candidate)
        if result is not None:
            current, evidence = result, candidate
            return complete()
        return None

    async def verify_medicare_protection():
        nonlocal evidence, current
        found = await prebooking_secondary.verify_medicare_protection(client, evidence, details, context or {}, service_date, inquiry_date, check_ids)
        if found:
            diagnostics["medicare_protection"] = found["status"]
            if found["status"] in {"qmb", "not_qmb"}:
                evidence = {**evidence, "_prebooking_medicare_protection": found}
                current = await price(evidence) or current
        return complete()

    async def inspect_diagnostics():
        prebooking_progress.publish("checking_transaction_status")
        if facts := await run_in_threadpool(prebooking_diagnostics.read):
            diagnostic_facts.update(facts)
        return None  # Diagnostics never supply an amount or override a payer response.

    async def refresh_library():
        prebooking_progress.publish("checking_clinic_pricing")
        try:
            facts = await run_in_threadpool(prebooking_library.inspect, practice_id, payer,
                                           context or {}, evidence, lines, service_date)
        except Exception:
            facts = {"source_unreadable": True}
        diagnostics["library"] = facts
        return await retry_calculation()

    async def read_payer_knowledge():
        prebooking_progress.publish("checking_payer_rules")
        diagnostics["payer_rules"] = prebooking_knowledge.for_scope(payer, evidence, gaps_now())
        return None

    async def discover_plan():
        prebooking_progress.publish("searching_records")
        nonlocal plan_identity, registered, evidence, current
        if portal:
            return None
        found = prebooking_plan_identity.from_coverage(registered)
        if not found.get("cms_plan_id") and not found.get("conflict"):
            found = await prebooking_plan_identity.from_card(practice_id, details, payer, service_date, registered)
        if policy := found.pop("policy", None):
            registered = policy
            if prebooking_ecw.update_policy_multiplicity(details, policy):
                current = await price(evidence) or current
        if found.get("provider_phone"):
            evidence = {**evidence, "_prebooking_card_contact": found["provider_phone"]}
        previous, new = plan_identity.get("cms_plan_id"), found.get("cms_plan_id")
        merged = prebooking_plan_identity.reconcile_identifiers({item for item in (previous, new) if item})
        plan_identity = {**found, **merged, "status": "conflicting_plan_identifiers" if merged["conflict"] else found.get("status")}
        diagnostics["plan_identity"] = {key: value for key, value in plan_identity.items()
                                        if key in {"status", "source", "cms_plan_id", "conflict"}}
        return None

    async def research_plan():
        prebooking_progress.publish("checking_payer_rules")
        nonlocal current, evidence
        identifier = plan_identity.get("cms_plan_id")
        topic = argument("topic", "all")
        found = await run_in_threadpool(prebooking_public_plans.research, identifier, service_date[:4],
                                       payer["displayName"], topic, payer)
        research_topics_attempted.add(topic)
        if topic == "all":
            research_topics_attempted.update({"specialist_office", "diagnostic"})
        diagnostics["plan_research"] = found
        if found.get("status") == "rules_recovered":
            prior = evidence.get("_prebooking_plan_research") or {}
            if prior.get("plan_id") == found.get("plan_id"):
                found = {**found, "rules": {**prior.get("rules", {}), **found["rules"]},
                         "sources": prior.get("sources", []) + [source for source in found["sources"]
                                                               if source not in prior.get("sources", [])]}
            candidate = {**evidence, "_prebooking_plan_research": found}
            revised = await price(candidate)
            if revised is not None:
                current, evidence = revised, candidate
        return complete()

    async def read_financial_policy():
        prebooking_progress.publish("checking_secondary_coverage")
        nonlocal registered, current
        if portal:
            return None
        found = await prebooking_ecw.corroborate(practice_id, details, payer, service_date)
        diagnostics["coverage_policy"] = "matched" if found else "no_bound_policy"
        if found:
            registered = found
            if prebooking_ecw.update_policy_multiplicity(details, registered):
                current = await price(evidence) or current
        return complete()

    def unresolved_lines():
        priced = {row.get("code") for row in (current or {}).get("lines") or []
                  if type(row.get("patient_cents")) is int}
        return [line for line in lines if line["code"] not in priced
                or visit_estimate.service_type(line["code"], {}) in unresolved - recovered_categories]

    def pending_categories():
        return sorted({category for line in unresolved_lines() for category in prebooking_evidence.inquiry_categories(line, (context or {}).get("place_of_service"))}
                      - category_attempts - set(evidence.get("_service_payloads") or {}) - prebooking_evidence.returned_remote_category(current))

    def pending_lines():
        return [line["id"] for line in unresolved_lines() if not line.get("modifiers") and line["id"] not in cpt_attempts
                and line["id"] not in (evidence.get("_procedure_payloads") or {})
                and (visit_estimate.service_type(line["code"], {}) or "30") not in generic_categories]

    async def apply_document_rule():
        nonlocal current, evidence
        candidate = documents.select_rule(argument("rule"), evidence)
        if candidate:
            revised = await price(candidate)
            if revised is not None:
                current, evidence = revised, candidate
        return complete()
    def available():
        gaps = gaps_now()
        findings = review()
        descriptive_gaps = findings["missing_fields"] or findings["conflicting_accumulators"]
        tools = {}
        has_raw = evidence.get("x12") or any(source.get("x12") for source in (evidence.get("_service_payloads") or {}).values())
        if has_raw:
            tools["inspect_raw_271"] = inspect_raw
        if descriptive_gaps or gaps & (_PAYER_GAPS | {"clinic_rate", "network_tier"}):
            tools["read_clinical_library"] = refresh_library
        if descriptive_gaps or gaps & (_PAYER_GAPS | {"clinic_rate"}):
            tools["read_payer_knowledge"] = read_payer_knowledge
            if (not portal and not stedi_payers.original_medicare_route(payer)
                    and not plan_identity.get("cms_plan_id") and not plan_identity.get("conflict")):
                tools["discover_plan_identity"] = discover_plan
            if plan_identity.get("cms_plan_id") and not plan_identity.get("conflict") and "all" not in research_topics_attempted:
                tools["research_plan_documents"] = research_plan
            if not portal and not (current or {}).get("qmb_protected") and ("billing_protection" in gaps or not registered.get("member_id") or registered.get("multiple") and not registered.get("other_policies")):
                tools["read_financial_policy"] = read_financial_policy
            documents.payload = evidence
            documents.set_topics(gaps, lines, provider, (context or {}).get("place_of_service"))
            documents.configure_rates(gaps, context or {}, lines, details, registered, client, (current or {}).get("network_status"))
            tools.update(documents.actions())
            if documents.validated_rules(evidence, (evidence.get("_prebooking_plan_research") or {}).get("plan_id") or plan_identity.get("cms_plan_id"), lines, provider,
                                        (context or {}).get("place_of_service"), (current or {}).get("network_status")):
                tools["apply_document_rule"] = apply_document_rule
        protected = current and (current.get("qmb_protected") or current.get("cost_share_protected"))
        paid_deadline = any(recovery.attempts.get(tool) == "source_deadline"
            for tool in ("targeted_service_inquiry", "targeted_category_inquiry",
                         "verify_secondary_benefits", "check_payer_coordination", "check_medicare_protection"))
        if (not uncertain and not paid_deadline and not protected and context
                and (gaps & {"secondary_coverage", "billing_protection"} or registered.get("other_policies") or registered.get("multiple"))):
            if (payer.get("transactionSupport") or {}).get("coordinationOfBenefits") == "SUPPORTED":
                tools["check_payer_coordination"] = check_coordination
            tools["verify_secondary_benefits"] = verify_secondary
        execution = prebooking_runtime.current.get()
        can_submit = (not uncertain and not paid_deadline and not protected and (not has_raw or "inspect_raw_271" in recovery.attempts)
                      and (execution is None or execution.seconds_left() > 4))
        if can_submit and "billing_protection" in gaps and context and prebooking_secondary.medicare_member_identifier(evidence, details):
            tools["check_medicare_protection"] = verify_medicare_protection
        if can_submit and gaps & {"cost_sharing", "deductible", "out_of_pocket", "service_coverage", "payer_requirements", "payer_allowance", "calculation_evidence"} and context:
            if not stedi_payers.original_medicare_route(payer):
                if pending_lines():
                    tools["targeted_service_inquiry"] = targeted_check
                if pending_categories():
                    tools["targeted_category_inquiry"] = targeted_category
        if (uncertain or paid_deadline or current is None or unresolved - recovered_categories or gaps & {"calculation_evidence", "cost_sharing"}) and os.getenv("PREBOOKING_DIAGNOSTICS_LOG_GROUP"):
            tools["read_transaction_diagnostics"] = inspect_diagnostics
        if "calculation_evidence" in gaps or "clinic_rate" in gaps and documents.rate_status == "complete":
            tools["retry_financial_calculation"] = retry_calculation
        return tools
    recovery = prebooking_agent.Recovery(max_actions=max(22, len(lines) * 2 + 16), stage="financial_evidence",
        attempts=saved.get("attempts") or {}, scopes={tuple(scope) for scope in saved.get("scopes", []) if scope[0] != "research_public_rates"})

    async def checkpoint():
        if execution:
            await execution.save_checkpoint({"evidence": evidence, "check_ids": check_ids, **binding,
                "registered": registered, "uncertain": uncertain, "plan_identity": plan_identity,
                "coordination": coordination, "coordination_checked": coordination_checked, "secondary_contact": secondary_contact,
                "attempts": recovery.attempts, "scopes": [list(scope) for scope in recovery.scopes],
                "recovered_categories": sorted(recovered_categories, key=lambda value: value or ""), "cpt_attempts": sorted(cpt_attempts),
                "category_attempts": sorted(category_attempts), "generic_categories": sorted(generic_categories),
                "research_topics_attempted": sorted(research_topics_attempted), "diagnostics": diagnostics,
                "documents": documents.snapshot(), "phase": prebooking_evidence.progress_phase(recovery.last_action)})

    def facts():
        return {
            **prebooking_knowledge.facts("billing_protection" if "billing_protection" in gaps_now() else None),
            "cause": "financial_evidence", "gaps": sorted(gaps_now()), **review(),
            "completed_service_categories": sorted(evidence.get("_service_payloads") or {}),
            "financial_state": prebooking_evidence.pricing_facts(current),
            "uncertain_submission": uncertain, "diagnostics": diagnostic_facts, "evidence_summary": diagnostics,
            "tool_inputs": {
                **({"targeted_service_inquiry": {"line": pending_lines()}} if pending_lines() else {}),
                **({"targeted_category_inquiry": {"category": pending_categories()}} if pending_categories() else {}),
                "research_plan_documents": {"topic": [topic for topic in ("all", "specialist_office", "diagnostic") if topic not in research_topics_attempted]},
                **documents.tool_inputs(),
            },
            **documents.facts(),
            "plan_identifier_available": bool(plan_identity.get("cms_plan_id")),
            "procedure_inquiry_returns_generic_evidence": sorted(generic_categories),
        }

    def revision(name: str) -> str:
        services = evidence.get("_service_payloads") or {}
        procedures = evidence.get("_procedure_payloads") or {}
        if name == "research_plan_documents":
            return str(plan_identity.get("cms_plan_id") or "") + ",".join(sorted(research_topics_attempted))
        if name == "targeted_service_inquiry":
            return ",".join(sorted(cpt_attempts))
        if name == "targeted_category_inquiry":
            return ",".join(sorted(category_attempts))
        if name == "inspect_raw_271":
            raw = [evidence.get("x12"), *(row.get("x12") for row in services.values())]
            return hashlib.sha256(json.dumps(raw).encode()).hexdigest()
        if name == "read_clinical_library":
            return json.dumps([commercial.plan_details(evidence).get("names"), sorted(services), sorted(procedures)])
        if name == "check_medicare_protection":
            return str(bool(prebooking_secondary.medicare_member_identifier(evidence, details)))
        if name in {"read_payer_knowledge", "retry_financial_calculation", "verify_secondary_benefits"}:
            return json.dumps([sorted(gaps_now()), sorted(services), sorted(procedures), documents.rate_status], sort_keys=True)
        return documents.revision(name)

    if not stop():
        prebooking_progress.publish("recovering_eligibility")
    await recovery.run(available, facts, stop=stop, revision=revision, checkpoint=checkpoint, report=lambda name, result: {
        **facts(), "outcome": "evidence_reconciled" if stop() else
        "evidence_updated" if result is not None else "gaps_remain"})
    if documents.rate_status == "pending" and gaps_now() & {"clinic_rate", "payer_allowance"}:
        recovery.stop_reason = "request_deadline"
    if current is not None:
        current["benefit_review"] = {**review(), "stop_reason": recovery.stop_reason,
                                     "plan_research": diagnostics.get("plan_research"),
                                     "plan_identity": diagnostics.get("plan_identity"),
                                     "document_rules": list((evidence.get("_prebooking_document_rules") or {}).values()),
                                     "public_rate_research": documents.rate_status, "historical_claim_research": (documents.claim_evidence or {}).get("status"),
                                     "equivalent_procedure_responses": sorted(generic_categories)}
        current["coordination_status"] = diagnostics.get("secondary_status") or diagnostics.get("coordination_status")
        if secondary_contact:
            current["_secondary_contact"] = secondary_contact
        current["_financial_recovery"] = {"uncertain_submission": uncertain or any(recovery.attempts.get(tool) == "source_deadline"
                                            for tool in ("targeted_service_inquiry", "targeted_category_inquiry", "verify_secondary_benefits",
                                                         "check_payer_coordination", "check_medicare_protection")), "attempts": recovery.attempts,
                                          "stop_reason": recovery.stop_reason}
    return current, evidence, unresolved - recovered_categories
