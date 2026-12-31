"""Offer independent financial inquiry scopes based on material calculator gaps."""
import hashlib
import json

from app.insurance import commercial, prebooking_evidence, prebooking_recovery, prebooking_secondary, stedi_payers, visit_estimate
from app.logs.collection_audit import collection_event

SERVICE_TOOLS = {'targeted_service_inquiry', 'targeted_category_inquiry'}
PAID_TOOLS = SERVICE_TOOLS | {'verify_secondary_benefits',
              'check_payer_coordination', 'check_medicare_protection'}


def restore_execution(execution, saved):
    if execution:
        execution.role = "insurance_researcher"
        execution.transaction_states.update(saved.get("transaction_states") or {})
        execution.financial_cross_review_done = bool(saved.get("financial_cross_review_done"))
        execution.financial_proposal = saved.get("financial_proposal")


def rate_research_menu(tools, gaps, recovery, revision, accept_arrival, requested_evidence):
    rate_gaps = {'clinic_rate', 'payer_allowance'}
    pending_diagnostics = {name: tools[name] for name in ("review_home_plan_benefits", "read_historical_claim_evidence")
                           if name in tools and (name, revision(name)) not in recovery.scopes}
    if pending_diagnostics and gaps & {"cost_sharing", "deductible", "service_coverage", "out_of_pocket", "calculation_evidence"}:
        return pending_diagnostics
    if not gaps & rate_gaps:
        return {}
    if requested_evidence in tools and (requested_evidence, revision(requested_evidence)) not in recovery.scopes:
        return {}
    rate_sources = {'read_clinical_library', 'find_library_documents', 'search_library_document',
                    'read_historical_claim_evidence', 'research_public_rates', 'retry_financial_calculation'}
    pending = {name: action for name, action in tools.items() if name in rate_sources
               and (name, revision(name)) not in recovery.scopes}
    return pending or ({'accept_supported_arrival': accept_arrival} if gaps <= rate_gaps else {})


def _reported_product_conflict(primary, additional) -> bool:
    """Two explicit incompatible policy identifiers defeat a no-values deposit."""
    from app.insurance import identity

    first, second = commercial.plan_details(primary), commercial.plan_details(additional)
    for key in ("group_number", "plan_number"):
        if first.get(key) and second.get(key) and identity.normalized(first[key]) != identity.normalized(second[key]):
            return True
    names = {identity.normalized(name) for name in first.get("names") or [] if name}
    other_names = {identity.normalized(name) for name in second.get("names") or [] if name}
    return bool(names and other_names and names.isdisjoint(other_names))


def signatures(evidence: dict) -> set:
    sources = [evidence, *(evidence.get("_service_payloads") or {}).values()]
    return {prebooking_evidence.signature(source) for source in sources}


def observe_reply(reply, tool, primary, evidence, details, payer, provider_npi, signatures, category=None):
    if category is not None:
        record_retained_conflict(reply, evidence, category)
    fresh = prebooking_recovery.payload_of(reply)
    if not fresh or reply.get("outcome") != "complete":
        return evidence, False
    if "cigna" in str(payer.get("displayName") or "").casefold():
        from app.insurance import prebooking, prebooking_requirements
        from app.insurance.prebooking_reference_pricing import no_value_reply_disqualifies
        if (no_value_reply_disqualifies(fresh, provider_npi) or not prebooking.matches_identity(fresh, details)
                or not prebooking_requirements.same_payer(fresh, payer)
                or _reported_product_conflict(primary, fresh)):
            evidence = {**evidence, "_prebooking_additional_financial_conflict": True}
    if not prebooking_evidence.bound_service_reply(primary, fresh, details, payer, provider_npi):
        collection_event("prebooking_evidence_received", stage="financial_evidence", source=tool,
                         outcome="rejected", reason_code="member_plan_provider_unbound")
        return evidence, False
    if prebooking_secondary.medicare_member_identifier(fresh, details):
        evidence = {**evidence, "_prebooking_protection_payload": fresh}
    if tool == "targeted_service_inquiry":
        from app.insurance import stedi_cpt_authorization
        facts = stedi_cpt_authorization.inquiry_facts(fresh)
        if facts:
            evidence = {**evidence, "_prebooking_inquiry_facts": {
                **(evidence.get("_prebooking_inquiry_facts") or {}), **facts}}
    digest = prebooking_evidence.signature(fresh)
    equivalent = digest in signatures
    signatures.add(digest)
    collection_event("prebooking_evidence_received", stage="financial_evidence", source=tool,
                     outcome="equivalent_response" if equivalent else "new_evidence", evidence_digest=digest)
    return evidence, equivalent


async def procedure_evidence(reply, evidence, details, payer, provider, day, line, pos, client, ids, current):
    from app.insurance import prebooking_home_plan

    bound = prebooking_evidence.bind_cpt(reply, evidence, details, payer, provider["npi"], day, line, pos)
    if reply.get("outcome") != "complete":
        return evidence, bound
    # A receipt can be bound to the procedure while its authorization indicator is unknown.
    # Retain the local evidence unless the home plan supplies applicable procedure evidence.
    evidence, home = await prebooking_home_plan.recover(client, details, payer, provider, day, line, pos, ids, evidence, current)
    return evidence, home or bound


def pending_service_lines(lines, current, unresolved):
    combined = ((current or {}).get("_pricing_scope") or {}).get("combined_copay")
    if combined:
        # Never request the already proven diagnostic rows just because
        # the shared copay has no arbitrary per-CPT allocation.
        return [line for line in lines if line["code"] == combined["office_code"] and
                (combined["office_rule"] == "unresolved" or "98" in unresolved)]
    # Match the selected line order, rather than treating repeated CPTs as
    # interchangeable. A priced modifier/unit combination cannot clear another.
    prices = (current or {}).get("lines") or []
    pending = [line for index, line in enumerate(lines)
               if index >= len(prices) or type(prices[index].get("patient_cents")) is not int
               or visit_estimate.service_type(line["code"], {}) in unresolved]
    collection = (current or {}).get("collection") or {}
    if collection.get("basis") != "independent_component" or not collection.get("amount_cents"):
        return pending
    # Only skip a settled component when its scheduling checks are settled too.
    from app.insurance import cpt_rules, prebooking_booking
    scope = current.get("_pricing_scope") or {}
    return [line for line in pending if cpt_rules.service_definition(line["code"])["group"] != "visit"
            or visit_estimate.service_type(line["code"], {}) in unresolved
            or prebooking_booking._service_checks([line], scope, current.get("network_status"))]


def pending_categories(lines, context, attempts, evidence, current):
    categories = {category for line in lines for category in prebooking_evidence.inquiry_categories(
        line, (context or {}).get("place_of_service"))}
    return sorted(categories - attempts - set(evidence.get("_service_payloads") or {})
                  - prebooking_evidence.returned_remote_category(current))


def pending_procedures(lines, attempts, evidence, generic_categories):
    return [line["id"] for line in lines if not line.get("modifiers") and line["id"] not in attempts
            and line["id"] not in (evidence.get("_procedure_payloads") or {})
            and (visit_estimate.service_type(line["code"], {}) or "30") not in generic_categories]


def home_plan_pending(estimate: dict | None, evidence: dict, lines: list, gaps: set[str]) -> bool:
    """Keep a verified alternate's unresolved procedure ahead of indirect document research."""
    result = estimate or {}
    if (result.get("collection") or {}).get("basis") != "independent_component" or not lines:
        return False
    if result.get("original_medicare") or result.get("qmb_protected") or result.get("cost_share_protected"):
        return False
    if not gaps & {"service_coverage", "payer_requirements", "cost_sharing", "deductible", "out_of_pocket"}:
        return False
    if gaps & {"billing_protection", "secondary_coverage", "provider_network", "plan_product", "network_tier"}:
        return False
    plan = commercial.plan_details(evidence)
    return bool((plan.get("verification_payer") or {}).get("payer_id") and plan.get("group_number"))


def prioritize_exact_service(tools: dict, estimate: dict | None, gaps: set[str]) -> dict:
    """Resolve missing service-specific terms before slower indirect research when the plan is already bound."""
    from app.insurance import identity, network_participation, prebooking_benefit_review
    result = estimate or {}
    scope = result.get("_pricing_scope") or {}
    benefits = scope.get("benefits") or {}
    if ("targeted_service_inquiry" not in tools
            or prebooking_benefit_review.supported_collection(result) or scope.get("arrival_scenarios")
            or not gaps & {"cost_sharing", "deductible", "out_of_pocket", "service_coverage", "calculation_evidence"}
            or gaps & {"billing_protection", "secondary_coverage", "provider_network", "plan_product", "network_tier"}
            or not identity.patient_benefits_bound(scope.get("comparison") or {})
            or benefits.get("active") is not True or benefits.get("service_date_matches") is False
            or not network_participation.verified_in_network(benefits)
            or any(benefits.get(key) for key in ("source_errors", "coverage_status_conflict", "coverage_dates_invalid", "has_secondary"))):
        return tools
    exact_sources = {"inspect_raw_271", "targeted_service_inquiry", "targeted_category_inquiry"}
    return {name: action for name, action in tools.items() if name in exact_sources}


def available_inquiries(gaps, context, protected, evidence, payer, details, registered, attempts, has_raw,
                        pending_lines, pending_categories):
    """A prior deadline or an uncertain different transaction cannot suppress
    the independent protection, coordination and exact service scopes. Each
    actual submission is guarded by its own durable transaction journal.
    """
    if protected or not context:
        return []
    names = []
    if not evidence.get('_prebooking_hets_msp') and (
            gaps & {'secondary_coverage', 'billing_protection'} or registered.get('other_policies') or registered.get('multiple')):
        if (payer.get('transactionSupport') or {}).get('coordinationOfBenefits') == 'SUPPORTED':
            names.append('check_payer_coordination')
        names.append('verify_secondary_benefits')
    if has_raw and 'inspect_raw_271' not in attempts:
        return names
    if 'billing_protection' in gaps and prebooking_secondary.protection_relevant(evidence):
        names.append('check_medicare_protection')
    if gaps & {'cost_sharing', 'deductible', 'out_of_pocket', 'service_coverage', 'payer_requirements',
               'payer_allowance', 'calculation_evidence'} and not stedi_payers.original_medicare_route(payer):
        if pending_lines:
            names.append('targeted_service_inquiry')
        if pending_categories:
            names.append('targeted_category_inquiry')
    return names



def service_category_evidence(reply, category, evidence, details, payer, provider, day, lines, context, explicit_date):
    from app.insurance import prebooking

    source = prebooking_recovery.payload_of(reply)
    if (reply.get("outcome") != "complete"
            or not prebooking_evidence.bound_service_reply(evidence, source, details, payer, provider["npi"])
            or not prebooking.confirmed_service_category(source, category, day, lines, provider, context, explicit_date=explicit_date)):
        return None
    services = evidence.get("_service_payloads") or {}
    procedures = dict(evidence.get("_procedure_payloads") or {})
    pos = (context or {}).get("place_of_service")
    for line in lines:
        if category in prebooking_evidence.inquiry_categories(line, pos):
            if bound := prebooking_evidence.bind_cpt(reply, evidence, details, payer, provider["npi"], day, line, pos):
                procedures[line["id"]] = bound
    return {**evidence, "_service_payloads": {**services, category: source}, "_procedure_payloads": procedures}


async def retained_balance(client, details, payer, provider, day, lines, context, evidence, current, ids):
    """Look for missing balances in existing medical and planned service receipts before a paid inquiry."""
    import asyncio
    from app.insurance import (identity, prebooking, prebooking_271, prebooking_requirements,
                               prebooking_runtime, prebooking_transaction_lookup as lookup)
    from app.insurance.stedi_benefits.fields import _stedi_entries

    execution = prebooking_runtime.current.get()
    if (not execution or not execution.practice_id or execution.seconds_left() < 18
            or not context or not provider.get("npi") or stedi_payers.original_medicare_route(payer)
            or "out_of_pocket" not in (current or {}).get("financial_gaps", [])
            or not prebooking_evidence.bound_service_reply(evidence, evidence, details, payer, provider["npi"])):
        return evidence
    aliases = {key: identity.normalized(payer["stediId"]) for key in prebooking_requirements.route_ids(payer)}
    categories = {"30"}
    for line in lines:
        categories.update(prebooking_evidence.inquiry_categories(line, context.get("place_of_service")))
    services = dict(evidence.get("_service_payloads") or {})
    changed = False
    for category in sorted(categories - services.keys()):
        if execution.seconds_left() < 15:
            break
        body = prebooking.request_body(details, payer, provider, service_type=category, service_date=day)
        try:
            matches = await asyncio.wait_for(lookup.retained_exact(client, body, day=day, aliases=aliases),
                                             min(10, execution.seconds_left() - 10))
        except asyncio.TimeoutError:
            break
        reply = lookup._bound_reply(matches, body, details, payer, bind_provider=True)
        if not reply or reply.get("outcome") != "complete":
            continue
        doc = reply["payload"]
        if (doc.get("id") == evidence.get("id")
                or not prebooking_evidence.bound_service_reply(evidence, doc, details, payer, provider["npi"])
                or prebooking.evaluate(doc, details, day)["status"] != "active_today"):
            continue
        doc = prebooking_271.recover(doc, details, provider["npi"]) or doc
        if doc.get("_prebooking_raw_conflicts") or not any(row.get("code") == "G" for row in _stedi_entries(doc)):
            continue
        if category != "30" and not prebooking.confirmed_service_category(
                doc, category, day, lines, provider, context, explicit_date=True):
            continue
        services[category] = doc
        prebooking_recovery.track_check(ids, reply)
        changed = True
    if not changed:
        return evidence
    collection_event("prebooking_evidence_received", stage="financial_evidence", source="retained_accumulators",
                     outcome="new_evidence")
    return {**evidence, "_service_payloads": services}


async def retained_category(client, details, payer, provider, day, categories):
    """Read only complete, date-matched category replies. Never submit a provisional order."""
    from app.insurance import prebooking, prebooking_transaction_lookup, prebooking_runtime

    execution = prebooking_runtime.current.get()
    if not execution or not execution.practice_id:
        return []
    results = []
    for category in categories:
        if execution.seconds_left() <= 15:
            break
        body = prebooking.request_body(details, payer, provider, service_type=category, service_date=day)
        reply = await prebooking_transaction_lookup.retained_general(
            client, body, details, payer, day, timeout=min(5, execution.seconds_left() - 10))
        if reply:
            results.append((category, reply))
    return results


def provisional_menu(gaps, context, current, evidence, payer, details, portal, coordination_checked,
                     tools, verify_medicare, read_policy, verify_coordination):
    """Research protections for provisional plans with no independent office component."""
    tools.pop("propose_financial_scenario", None)
    protected = current and (current.get("qmb_protected") or current.get("cost_share_protected"))
    if protected:
        return tools
    if context and "billing_protection" in gaps and prebooking_secondary.protection_relevant(evidence):
        tools["check_medicare_protection"] = verify_medicare
    if not portal and gaps & {"billing_protection", "secondary_coverage"}:
        tools["read_financial_policy"] = read_policy
    if (context and gaps & {"billing_protection", "secondary_coverage"}
            and not evidence.get("_prebooking_hets_msp") and not coordination_checked
            and (payer.get("transactionSupport") or {}).get("coordinationOfBenefits") == "SUPPORTED"):
        tools["check_payer_coordination"] = verify_coordination
    return tools

def revision(name, evidence, registered, plan_identity, research_topics_attempted, cpt_attempts, category_attempts, details, gaps, documents):
    services = evidence.get("_service_payloads") or {}
    procedures = evidence.get("_procedure_payloads") or {}
    if name == "read_clinical_orders":
        return str(bool(registered.get("source")))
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
        from app.insurance.prebooking_protection_identity import chart_identifiers
        chart_mbis, chart_pcns = chart_identifiers(registered, details, registered.get("service_date"))
        members = prebooking_secondary.medicare_member_identifiers(evidence, details)
        return hashlib.sha256(json.dumps([sorted(members or chart_mbis), sorted(chart_pcns)]).encode()).hexdigest()
    if name in {"read_payer_knowledge", "retry_financial_calculation", "verify_secondary_benefits"}:
        return json.dumps([sorted(gaps), sorted(services), sorted(procedures), documents.rate_status], sort_keys=True)
    return documents.revision(name)


async def discover_provider_contact(evidence: dict, payer: dict, estimate: dict | None, diagnostics: dict) -> dict:
    """Look for an official provider number only after electronic source checks."""
    from fastapi.concurrency import run_in_threadpool
    from app.insurance import prebooking_provider_contact
    from app.insurance.prebooking_cash import public_program_reported
    found = await run_in_threadpool(prebooking_provider_contact.discover, payer, (estimate or {}).get("plan_type"),
                                   public_program_reported(evidence, commercial.plan_details(evidence)))
    diagnostics["provider_contact"] = "verified" if found else "not_verified"
    return {**evidence, "_prebooking_provider_contact": found} if found else evidence


def record_retained_conflict(reply: dict, evidence: dict, category: str | None) -> bool:
    """Keep a conflicting exact service receipt distinct from a merely missing reply."""
    if reply.get('outcome') != 'retained_receipt_conflict':
        return False
    prior = evidence.get('_prebooking_retained_scope_conflicts') or []
    evidence['_prebooking_retained_scope_conflicts'] = list(dict.fromkeys([*prior, category or '30']))
    return True


def unresolved_scope(unresolved: set, recovered: set, evidence: dict) -> set:
    # A broad category reply cannot settle conflicting exact scoped receipts.
    return (unresolved - recovered) | set(evidence.get('_prebooking_retained_scope_conflicts') or [])


def deductible_research(estimate: dict, gaps: set[str]) -> bool:
    """A supported arrival copay can coexist with a resolvable office deductible."""
    from app.insurance import cpt_rules, identity, network_participation
    if "deductible" not in gaps or estimate.get("network_status") != "in_network":
        return False
    scope = estimate.get("_pricing_scope") or {}
    benefits = scope.get("benefits") or {}
    plan = benefits.get("plan_details") or {}
    if (not plan.get("medicare_ppo_evidence") or plan.get("medicare_hmo_evidence")
            or not identity.patient_benefits_bound(scope.get("comparison"))
            or benefits.get("active") is not True or benefits.get("service_date_matches") is False
            or estimate.get("collection_blocker") or estimate.get("qmb_protected") or estimate.get("cost_share_protected")
            or not network_participation.verified_in_network(benefits)):
        return False
    return any(cpt_rules.service_definition(row["code"])["group"] == "visit"
               and (row.get("benefits") or {}).get("deductible_applies") is None
               for row in (scope.get("priced_rows") or {}).values())
