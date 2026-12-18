"""Offer independent financial inquiry scopes based on material calculator gaps."""
import hashlib
import json

from app.insurance import commercial, prebooking_secondary, stedi_payers

PAID_TOOLS = {'targeted_service_inquiry', 'targeted_category_inquiry', 'verify_secondary_benefits',
              'check_payer_coordination', 'check_medicare_protection'}


def available_inquiries(gaps, context, protected, evidence, payer, details, registered, attempts, has_raw,
                        pending_lines, pending_categories):
    """A prior deadline or an uncertain different transaction cannot suppress
    the independent protection, coordination and exact service scopes. Each
    actual submission is guarded by its own durable transaction journal.
    """
    if protected or not context:
        return []
    names = []
    if gaps & {'secondary_coverage', 'billing_protection'} or registered.get('other_policies') or registered.get('multiple'):
        if (payer.get('transactionSupport') or {}).get('coordinationOfBenefits') == 'SUPPORTED':
            names.append('check_payer_coordination')
        names.append('verify_secondary_benefits')
    if has_raw and 'inspect_raw_271' not in attempts:
        return names
    if 'billing_protection' in gaps and prebooking_secondary.medicare_member_identifier(evidence, details):
        names.append('check_medicare_protection')
    if gaps & {'cost_sharing', 'deductible', 'out_of_pocket', 'service_coverage', 'payer_requirements',
               'payer_allowance', 'calculation_evidence'} and not stedi_payers.original_medicare_route(payer):
        if pending_lines:
            names.append('targeted_service_inquiry')
        if pending_categories:
            names.append('targeted_category_inquiry')
    return names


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
        return str(bool(prebooking_secondary.medicare_member_identifier(evidence, details)))
    if name in {"read_payer_knowledge", "retry_financial_calculation", "verify_secondary_benefits"}:
        return json.dumps([sorted(gaps), sorted(services), sorted(procedures), documents.rate_status], sort_keys=True)
    return documents.revision(name)
