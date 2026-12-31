"""Recover scoped payer evidence and rerun the existing previsit calculator."""
from __future__ import annotations
import os
from typing import Callable
import httpx
from psycopg import Error as DatabaseError
from fastapi.concurrency import run_in_threadpool
from app.api.routers.staff_flow import prebooking_progress, prebooking_scenario_decision
from app.insurance import (commercial, prebooking, prebooking_271, prebooking_agent, prebooking_benefit_review, prebooking_coordination, prebooking_diagnostics, prebooking_ecw, prebooking_knowledge, prebooking_library, prebooking_secondary,
                           prebooking_recovery, prebooking_runtime, stedi_payers, visit_estimate)
from app.insurance import prebooking_stall, cpt_rules, prebooking_clinical_evidence, prebooking_evidence, prebooking_financial_tools, prebooking_trace, prebooking_plan_identity, prebooking_public_plans, prebooking_protection_recovery
from app.insurance.prebooking_document_recovery import DocumentRecovery
from app.logs.collection_audit import collection_event
from app.insurance.stedi_benefits.fields import _procedure, _stedi_entries
_PARSE_ERRORS = (ValueError, TypeError, KeyError, AttributeError, IndexError, ArithmeticError)
_PAYER_GAPS = {"plan_product", "provider_network", "cost_sharing", "deductible", "out_of_pocket",
               "payer_allowance", "service_coverage", "payer_requirements", "secondary_coverage",
               "billing_protection", "calculation_evidence", "diagnosis_applicability"}
async def reprice(calculate: Callable, *, practice_id: str, details: dict, context: dict | None,
                  payer: dict, provider: dict, payload: dict, service_date: str, lines: list[dict],
                  client, check_ids: list[str], unresolved: set, provisional: bool,
                  uncertain: bool, inquiry_date: str | None = None, ecw_policy: dict | None = None, portal: bool = False) -> tuple[dict | None, dict, set]:
    async def price(evidence: dict) -> dict | None:
        prebooking_ecw.update_policy_multiplicity(details, registered)
        prebooking_progress.publish("calculating_collection")
        try:
            calculated = await run_in_threadpool(calculate, practice_id, details, context, payer,
                                                 provider, evidence, service_date, lines)
            if calculated is not None:
                prebooking_trace.calculation(calculated)
            return calculated
        except (DatabaseError, *_PARSE_ERRORS):
            return None
    execution = prebooking_runtime.current.get()
    saved = execution.checkpoint if execution else {}
    binding = prebooking_evidence.checkpoint_binding(practice_id, details, context, payer, provider, service_date, lines, payload)
    if prebooking_evidence.checkpoint_matches(saved, binding, payload):
        payload = saved["evidence"]
        check_ids.extend(receipt for receipt in saved.get("check_ids", []) if receipt not in check_ids)
        uncertain = uncertain or saved.get("uncertain", False)
    else:
        saved = {}
        if not uncertain and context:
            payload = await prebooking_protection_recovery.bind_retained_protection(
                client, payload, details, context, service_date, inquiry_date, check_ids)
    registered = saved.get("registered") or ecw_policy or {}
    prebooking_financial_tools.restore_execution(execution, saved)
    if diagnoses := saved.get("verified_diagnoses_by_code"): details["verified_diagnoses_by_code"] = diagnoses
    current, evidence = await prebooking_runtime.required("calculate_collection", lambda: price(payload)), payload
    if not saved and not uncertain:
        evidence = await prebooking_financial_tools.retained_balance(
            client, details, payer, provider, service_date, lines, context, payload, current, check_ids)
        if evidence is not payload:
            current = await price(evidence) or current
    coordination, secondary_contact, recovered_categories = saved.get("coordination") or {}, saved.get("secondary_contact"), set(saved.get("recovered_categories", []))
    diagnostic_facts, coordination_checked = {}, bool(saved.get("coordination_checked"))
    cpt_attempts, category_attempts = set(saved.get("cpt_attempts", [])), set(saved.get("category_attempts", []))
    plan_identity = saved.get("plan_identity") or prebooking_plan_identity.from_payer(payload)
    received_signatures = prebooking_financial_tools.signatures(evidence)
    generic_categories = set(saved.get("generic_categories", []))
    documents = DocumentRecovery(practice_id, payer, payload, service_date)
    documents.restore(saved.get("documents") or {})
    if documents.restore_historical_rates(details): current = await price(evidence) or current
    research_topics_attempted, accepted_arrival = set(saved.get("research_topics_attempted", [])), None
    requested_evidence, review_round = saved.get("requested_financial_evidence"), saved.get("financial_review_round", 0)
    argument = lambda name, default=None: execution.arguments.get(name, default) if execution else default
    def observe_reply(reply, tool, category=None):
        nonlocal evidence
        evidence, equivalent = prebooking_financial_tools.observe_reply(reply, tool, payload, evidence, details, payer, provider["npi"], received_signatures, category)
        return equivalent
    def unresolved_scope() -> set: return prebooking_financial_tools.unresolved_scope(unresolved, recovered_categories, evidence)
    def gaps_now() -> set:
        gaps = {"service_noncovered"} if prebooking_benefit_review.public_noncoverage(current) else set((current or {}).get("financial_gaps") or [])
        if current is None or not gaps and not prebooking_benefit_review.supported_collection(current) and not any((current or {}).get(key) for key in ("qmb_protected", "cost_share_protected")):
            gaps.add("calculation_evidence")
        if unresolved_scope():
            gaps.add("service_coverage")
        return gaps
    def complete() -> dict | None: return current if current and prebooking_benefit_review.supported_collection(current) and not unresolved_scope() else None
    def arrival_decision():
        blocked = provisional or uncertain or execution and "uncertain" in execution.transaction_states.values()
        return None if blocked else prebooking_benefit_review.arrival_candidate(current, gaps_now())
    def stop():
        if not provisional and not uncertain and prebooking_benefit_review.public_noncoverage(current):
            return "public_service_excluded"
        if complete() and not gaps_now():
            return "benefits_reconciled"
        if accepted_arrival is not None and accepted_arrival == arrival_decision():
            return "arrival_amount_supported"
        return None
    async def accept_supported_arrival():
        nonlocal accepted_arrival
        accepted_arrival = prebooking_benefit_review.accept_arrival(arrival_decision(), argument("rule", "rule_1"))
        return current if accepted_arrival else None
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
            reply = await prebooking_recovery.check(client, details, payer, provider, inquiry_date or service_date,
                check_ids, category or "30", procedure=line, pos=pos)
            cpt_attempts.add(line["id"])
            if prebooking_recovery.failure_kind(reply) == "uncertain_submission":
                uncertain = True
                break
            equivalent = observe_reply(reply, "targeted_service_inquiry", category or "30")
            evidence, bound = await prebooking_financial_tools.procedure_evidence(reply, evidence, details, payer, provider, service_date, line, pos, client, check_ids, current)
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
                        and not unresolved_scope()):
                    return result
        return None
    async def targeted_category():
        nonlocal current, evidence, uncertain
        pending = pending_categories()
        if not pending:
            return None
        if provisional:
            replies = await prebooking_financial_tools.retained_category(client, details, payer, provider, service_date, pending)
        else:
            category = argument("category") if argument("category") in pending else pending[0]
            reply = await prebooking_recovery.check(client, details, payer, provider, inquiry_date, check_ids, category, retry=True)
            category_attempts.add(category)
            if prebooking_recovery.failure_kind(reply) == "uncertain_submission":
                uncertain = True
                return None
            replies = [(category, reply)]
        for category, reply in replies:
            if provisional:
                prebooking_recovery.track_check(check_ids, reply)
            observe_reply(reply, "read_retained_service_benefits" if provisional else "targeted_category_inquiry", category)
            candidate = prebooking_financial_tools.service_category_evidence(
                reply, category, evidence, details, payer, provider, service_date, lines, context, bool(inquiry_date))
            if candidate and (revised := await price(candidate)) is not None:
                current, evidence = revised, candidate
                recovered_categories.add(category)
                if all(line["id"] in candidate["_procedure_payloads"] for line in lines if visit_estimate.service_type(line["code"], {}) is None):
                    recovered_categories.add(None)
                if result := complete():
                    return result
        return None
    async def retry_calculation():
        nonlocal current
        result = await price(evidence)
        if result is not None:
            current = result
        return complete()
    diagnostics: dict = saved.get("diagnostics") or {}
    async def check_coordination():
        nonlocal coordination_checked, current, evidence
        if coordination_checked:
            return None
        if found := await prebooking_coordination.check(client, evidence, details, payer, context or {}, service_date):
            coordination.update(found)
            diagnostics["coordination_status"] = found["status"]
            if found["status"] in {"primacy_conflict", "primacy_reported", "primacy_unmapped"}:
                evidence = {**evidence, "_prebooking_medicare_order_reported": True}
                current = await price(evidence) or current
        coordination_checked = True
        return None
    async def verify_secondary():
        prebooking_progress.publish("checking_secondary_coverage")
        nonlocal current, evidence, registered, secondary_contact
        if not registered and not portal:
            registered = await prebooking_ecw.policy(practice_id, details, service_date) or {}
            current = await price(evidence) or current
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
        if not (found.get("mode") or found.get("protection")):
            return None
        candidate = {**evidence, **({"_prebooking_medicare_protection": found["protection"]} if found.get("protection") else {}),
                    **({"_verified_coordination": {key: value for key, value in found.items() if key not in {"payer", "payer_payload", "protection"}}} if found.get("mode") else {})}
        result = await price(candidate)
        if result is not None:
            current, evidence = result, candidate
            return complete()
        return None
    async def verify_medicare_protection():
        nonlocal evidence, current, registered
        found, registered = await prebooking_protection_recovery.verify(client, practice_id, payer, evidence, details,
            registered, context or {}, service_date, inquiry_date, check_ids, diagnostics, portal=portal)
        if found and found["status"] in {"qmb", "not_qmb"}:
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
        diagnostics["payer_rules"] = prebooking_knowledge.for_scope(payer, evidence, gaps_now(),
            practice_id=practice_id, network=(current or {}).get("network_status"),
            pos=(context or {}).get("place_of_service"), telehealth_modality=details.get("telehealth_modality"))
        return None
    async def discover_plan():
        prebooking_progress.publish("searching_records")
        nonlocal plan_identity, registered, evidence, current
        if portal:
            return None
        found = prebooking_plan_identity.from_coverage(registered)
        if not found.get("cms_plan_id") and not found.get("conflict"):
            profile = await run_in_threadpool(prebooking_plan_identity.profile_rules, evidence, current or {}, payer, service_date)
            if profile.get("status") == "rules_recovered":
                candidate = {**evidence, "_prebooking_plan_research": profile}
                revised = await price(candidate)
                if revised is not None:
                    evidence, current = candidate, revised
                    diagnostics["plan_research"] = profile
                    diagnostics["plan_identity"] = {"status": "profile_consensus", "source": "public_cms_profile"}
                    if not gaps_now() & {"plan_product", "cost_sharing", "deductible", "out_of_pocket", "service_coverage", "payer_requirements"}:
                        return complete()
            found = await prebooking_plan_identity.from_card(practice_id, details, payer, service_date, registered)
        if policy := found.pop("policy", None):
            registered = policy
            current = await price(evidence) or current
        if found.get("provider_phone"):
            evidence = {**evidence, "_prebooking_card_contact": found["provider_phone"]}
        updated, profile_conflict = prebooking_plan_identity.reconcile_profile_and_card(evidence, found, diagnostics)
        if updated is not evidence:
            evidence, current = updated, await price(updated)
        previous, new = plan_identity.get("cms_plan_id"), found.get("cms_plan_id")
        merged = {"cms_plan_id": None, "conflict": True} if profile_conflict else prebooking_plan_identity.reconcile_identifiers({item for item in (previous, new) if item})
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
            current = await price(evidence) or current
        return complete()
    def unresolved_lines(): return prebooking_financial_tools.pending_service_lines(lines, current, unresolved_scope())
    def pending_categories(): return prebooking_financial_tools.pending_categories(unresolved_lines(), context, category_attempts, evidence, current)
    def pending_lines(): return prebooking_financial_tools.pending_procedures(unresolved_lines(), cpt_attempts, evidence, generic_categories)
    async def discover_provider_contact():
        nonlocal evidence
        evidence = await prebooking_financial_tools.discover_provider_contact(evidence, payer, current, diagnostics)
    async def read_clinical_orders():
        nonlocal registered, current
        if not registered:
            registered = await prebooking_ecw.corroborate(practice_id, details, payer, service_date) or {}
            current = await price(evidence) or current
        found = await prebooking_clinical_evidence.order_diagnoses(registered, details, lines, service_date)
        diagnostics["clinical_orders"] = "diagnosis_bound" if found else "no_applicable_order_diagnosis"
        if found:
            details["verified_diagnoses_by_code"] = found
            current = await price(evidence) or current
        return complete()
    async def apply_document_rule():
        nonlocal current, evidence
        candidate = documents.select_rule(argument("rule"), evidence)
        if candidate:
            revised = await price(candidate)
            if revised is not None:
                current, evidence = revised, candidate
        return complete()
    async def propose_financial_scenario():
        nonlocal requested_evidence
        selected = argument("rule")
        prebooking_scenario_decision.research_proposal(current, selected)
        available_sources = [name for name in available() if (name, revision(name)) not in recovery.scopes]
        requested_evidence = await prebooking_scenario_decision.request_additional_evidence(
            current, selected, available_sources, gaps_now(), recovery.attempts.copy())
    def available():
        gaps = gaps_now()
        tools = {}
        if prebooking_scenario_decision.proposals(current) and not (current or {}).get("collection_blocker"):
            tools["propose_financial_scenario"] = propose_financial_scenario
        has_raw = evidence.get("x12") or any(source.get("x12") for source in (evidence.get("_service_payloads") or {}).values())
        if has_raw:
            tools["inspect_raw_271"] = inspect_raw
        if not provisional and client and context and not uncertain and prebooking_financial_tools.home_plan_pending(current, evidence, pending_lines(), gaps):
            return {"inspect_raw_271": inspect_raw} if has_raw and "inspect_raw_271" not in recovery.attempts else {"targeted_service_inquiry": targeted_check}
        if prebooking_financial_tools.deductible_research(current or {}, gaps) and not plan_identity.get("conflict"):
            source = "research_plan_documents" if plan_identity.get("cms_plan_id") else "discover_plan_identity"
            if (source, revision(source)) not in recovery.scopes and (source != "discover_plan_identity" or not portal):
                return {**tools, source: research_plan if source == "research_plan_documents" else discover_plan}
        if (provisional and context and gaps & _PAYER_GAPS and pending_categories() and client is not None
                and not (current or {}).get("qmb_protected") and not (current or {}).get("cost_share_protected")):
            tools["read_retained_service_benefits"] = targeted_category
        if provisional and not cpt_rules.combined_diagnostic_scenario(lines):
            return prebooking_financial_tools.provisional_menu(gaps, context, current, evidence, payer, details,
                portal, coordination_checked, tools, verify_medicare_protection, read_financial_policy, check_coordination)
        if gaps & (_PAYER_GAPS | {"clinic_rate", "network_tier"}):
            tools["read_clinical_library"] = refresh_library
        if gaps & (_PAYER_GAPS | {"clinic_rate"}):
            tools["read_payer_knowledge"] = read_payer_knowledge
            if (not portal and not stedi_payers.original_medicare_route(payer)
                    and not plan_identity.get("cms_plan_id") and not plan_identity.get("conflict")
                    and prebooking_plan_identity.discovery_relevant(evidence, current or {}, gaps)):
                tools["discover_plan_identity"] = discover_plan
            if plan_identity.get("cms_plan_id") and not plan_identity.get("conflict") and "all" not in research_topics_attempted:
                tools["research_plan_documents"] = research_plan
            if not portal and not (current or {}).get("qmb_protected") and ("billing_protection" in gaps or not registered.get("member_id") or registered.get("multiple") and not registered.get("other_policies")):
                tools["read_financial_policy"] = read_financial_policy
            documents.payload = evidence
            documents.set_topics(gaps, lines, provider, (context or {}).get("place_of_service"))
            documents.configure_rates(gaps, context or {}, lines, details, registered, client, (current or {}).get("network_status"))
            tools.update(documents.actions(historical_claims=lambda: documents.historical_claims_and_reprice(details, retry_calculation), prioritize_home=not portal, scopes=recovery.scopes))
            if documents.validated_rules(evidence, (evidence.get("_prebooking_plan_research") or {}).get("plan_id") or plan_identity.get("cms_plan_id"), lines, provider,
                                        (context or {}).get("place_of_service"), (current or {}).get("network_status")):
                tools["apply_document_rule"] = apply_document_rule
            priority = documents.exact_commercial_pending() or ("apply_document_rule" if any(rule.get("kind") == "service_noncoverage" for rule in documents.rules.values()) else None)
            if priority in tools and (priority, revision(priority)) not in recovery.scopes:
                return {name: tools[name] for name in ("inspect_raw_271", priority) if name in tools}
        protected = current and (current.get("qmb_protected") or current.get("cost_share_protected"))
        paid_deadline = any(recovery.attempts.get(tool) == "source_deadline" for tool in prebooking_financial_tools.PAID_TOOLS)
        actions = {"check_payer_coordination": check_coordination, "verify_secondary_benefits": verify_secondary,
                   "check_medicare_protection": verify_medicare_protection, "targeted_service_inquiry": targeted_check,
                   "targeted_category_inquiry": targeted_category}
        tools.update({name: actions[name] for name in prebooking_financial_tools.available_inquiries(
            gaps, context, protected, evidence, payer, details, registered, recovery.attempts, has_raw,
            pending_lines(), pending_categories()) if not provisional or name not in prebooking_financial_tools.SERVICE_TOOLS})
        if "diagnosis_applicability" in gaps and not portal:
            tools["read_clinical_orders"] = read_clinical_orders
        if (uncertain or paid_deadline or current is None or unresolved_scope() or gaps & {"calculation_evidence", "cost_sharing"}) and os.getenv("PREBOOKING_DIAGNOSTICS_LOG_GROUP"):
            tools["read_transaction_diagnostics"] = inspect_diagnostics
        if "calculation_evidence" in gaps or "clinic_rate" in gaps and documents.rate_status == "complete":
            tools["retry_financial_calculation"] = retry_calculation
        if arrival_decision() and (not has_raw or "inspect_raw_271" in recovery.attempts):
            if pending_rates := prebooking_financial_tools.rate_research_menu(tools, gaps, recovery, revision, accept_supported_arrival, requested_evidence):
                return pending_rates
            tools["accept_supported_arrival"] = accept_supported_arrival
        if requested_evidence in tools and (requested_evidence, revision(requested_evidence)) not in recovery.scopes:
            check = tools[requested_evidence]
            async def answer_billing_review():
                nonlocal requested_evidence, review_round
                requested_evidence = None
                review_round += 1
                if execution:
                    execution.financial_cross_review_done = False
                return await check()
            return {requested_evidence: answer_billing_review}
        if ("targeted_service_inquiry", revision("targeted_service_inquiry")) not in recovery.scopes:
            tools = prebooking_financial_tools.prioritize_exact_service(tools, current, gaps)
        untried = {name for name in tools if (name, revision(name)) not in recovery.scopes}
        if (not provisional and prebooking_scenario_decision.can_review_sources(untried) and gaps & _PAYER_GAPS
                and "propose_financial_scenario" not in tools):
            tools["review_financial_evidence"] = propose_financial_scenario
        if not untried and gaps & _PAYER_GAPS and not evidence.get("_prebooking_provider_contact"):
            tools["discover_provider_contact"] = discover_provider_contact
        return tools
    recovery = prebooking_agent.Recovery(max_actions=max(22, len(lines) * 2 + 16), stage="financial_evidence",
        attempts=saved.get("attempts") or {}, scopes={tuple(scope) for scope in saved.get("scopes", []) if scope[0] != "research_public_rates"})
    async def checkpoint():
        if execution:
            await execution.save_checkpoint({"copay_preview": prebooking_benefit_review.copay_preview(current, arrival_decision()), "evidence": evidence, "check_ids": check_ids, **binding,
                "registered": registered, "uncertain": uncertain, "plan_identity": plan_identity,
                "verified_diagnoses_by_code": details.get("verified_diagnoses_by_code") or {},
                "transaction_states": execution.transaction_states,
                "coordination": coordination, "coordination_checked": coordination_checked, "secondary_contact": secondary_contact,
                "attempts": recovery.attempts, "scopes": [list(scope) for scope in recovery.scopes],
                "recovered_categories": sorted(recovered_categories, key=lambda value: value or ""), "cpt_attempts": sorted(cpt_attempts),
                "category_attempts": sorted(category_attempts), "generic_categories": sorted(generic_categories),
                "research_topics_attempted": sorted(research_topics_attempted), "diagnostics": diagnostics,
                "requested_financial_evidence": requested_evidence, "financial_review_round": review_round, "financial_cross_review_done": execution.financial_cross_review_done,
                "financial_proposal": execution.financial_proposal, "documents": documents.snapshot(),
                "phase": prebooking_evidence.progress_phase(recovery.last_action)})
    def facts():
        return {
            **prebooking_knowledge.facts("billing_protection" if "billing_protection" in gaps_now() else None),
            "cause": "financial_evidence", "gaps": sorted(gaps_now()), **prebooking_benefit_review.completeness(current),
            "completed_service_categories": sorted(evidence.get("_service_payloads") or {}),
            "financial_state": prebooking_evidence.pricing_facts(current), "combined_copay": ((current or {}).get("_pricing_scope") or {}).get("combined_copay"),
            "arrival_decision": arrival_decision(), "financial_scenarios": prebooking_scenario_decision.proposals(current),
            "billing_review_requested_source": requested_evidence,
            "uncertain_submission": uncertain, "diagnostics": diagnostic_facts, "evidence_summary": diagnostics,
            "tool_inputs": {
                **({"targeted_service_inquiry": {"line": pending_lines()}} if pending_lines() else {}),
                **({"targeted_category_inquiry": {"category": pending_categories()}} if pending_categories() else {}),
                **({"accept_supported_arrival": {"rule": ["rule_1"]}} if arrival_decision() else {}),
                "research_plan_documents": {"topic": [topic for topic in ("all", "specialist_office", "diagnostic") if topic not in research_topics_attempted]},
                **({"propose_financial_scenario": {"rule": list(prebooking_scenario_decision.proposals(current))}}
                   if prebooking_scenario_decision.proposals(current) else {}), **documents.tool_inputs(),
            },
            **documents.facts(),
            "plan_identifier_available": bool(plan_identity.get("cms_plan_id")),
            "procedure_inquiry_returns_generic_evidence": sorted(generic_categories),
        }
    def revision(name: str) -> str:
        if name in {"propose_financial_scenario", "review_financial_evidence"}:
            candidates = prebooking_scenario_decision.proposals(current)
            return str((sorted(gaps_now()), candidates, 0 if candidates else review_round))
        return prebooking_financial_tools.revision(name, evidence, registered, plan_identity,
            research_topics_attempted, cpt_attempts, category_attempts, details, gaps_now(), documents)
    if not stop():
        prebooking_progress.publish("recovering_eligibility")
        await checkpoint()
    await recovery.run(available, facts, stop=stop, revision=revision, checkpoint=checkpoint, report=lambda name, result: {
        **facts(), "outcome": "evidence_reconciled" if stop() else
        "evidence_updated" if result is not None else "gaps_remain"})
    if documents.rate_status == "pending" and gaps_now() & {"clinic_rate", "payer_allowance"}:
        recovery.stop_reason = "request_deadline"
    if not (provisional or uncertain) and recovery.stop_reason == "no_available_tools":
        revised = await prebooking_stall.financial(current, evidence, client, practice_id, payer, provider, context,
            details, service_date, inquiry_date, lines, registered, check_ids, gaps_now(), recovery, price, portal)
        if revised:
            current, evidence = revised
            await checkpoint()
    prebooking_benefit_review.finish_recovery(current, recovery, documents, diagnostics, evidence, generic_categories, secondary_contact, uncertain, execution)
    return current, evidence, unresolved_scope()
