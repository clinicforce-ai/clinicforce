"""Versioned payer and gateway guidance shipped with the runtime."""
VERSION = "2026-12-17.1"

# Every linked financial or operational claim has a narrow production rule.
# These source URLs do not authorize patient disclosure to a public endpoint.
SOURCES = {
    "stedi_aaa": "https://www.stedi.com/docs/healthcare/eligibility-troubleshooting",
    "stedi_discovery": "https://www.stedi.com/docs/healthcare/insurance-discovery",
    "cms_hets": "https://www.cms.gov/files/document/hets2026-2-hets-270-271-companion-guide-v15-1.pdf#page=33",
    "cms_qmb": "https://www.cms.gov/medicare/medicaid-coordination/about/qualified-medicare-beneficiary-program",
    "novitas_provider": "https://www.novitas-solutions.com/SupportFiles/webFiles/NovExternal/forms/GI-Request-Part-B.html",
    "bcbstx_provider": "https://www.bcbstx.com/provider/claims/claims-eligibility/ivr",
    "aetna_provider": "https://www.aetna.com/health-care-professionals/claims-payment-reimbursement/electronic-transaction-tools.html",
}

_RULES = {
    "patient_identity": ("stedi_aaa", "stedi_discovery"),
    "dependent_identity": ("stedi_aaa", "stedi_discovery"),
    "payer_route": ("stedi_aaa", "stedi_discovery"),
    "provider_access": ("stedi_aaa",),
    "billing_protection": ("cms_qmb",),
}


def facts(reason: str | None, *, original_medicare: bool = False) -> dict:
    rules = list(_RULES.get(reason, ()))
    if original_medicare:
        rules.append("cms_hets")
    return {"payer_knowledge_version": VERSION, "applicable_payer_rules": sorted(set(rules))}
