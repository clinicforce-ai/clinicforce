"""Versioned payer and gateway guidance shipped with the runtime."""
VERSION = "2026-12-18.1"

# Every linked financial or operational claim has a narrow production rule.
# These source URLs do not authorize patient disclosure to a public endpoint.
SOURCES = {
    "stedi_cob": "https://www.stedi.com/docs/healthcare/api-reference/post-coordination-of-benefits",
    "cms_medigap": "https://www.medicare.gov/health-drug-plans/medigap/basics/compare-plan-benefits",
    "cms_balances": "https://www.cms.gov/initiatives/your-patient-rights/medical-bill-rights/know-your-rights/insurance",
    "texas_balances": "https://www.tdi.texas.gov/medical-billing/index.html",
    "stedi_aaa": "https://www.stedi.com/docs/healthcare/eligibility-troubleshooting",
    "stedi_discovery": "https://www.stedi.com/docs/healthcare/insurance-discovery",
    "cms_hets": "https://www.cms.gov/files/document/hets2026-2-hets-270-271-companion-guide-v15-1.pdf#page=33",
    "cms_qmb": "https://www.cms.gov/medicare/medicaid-coordination/about/qualified-medicare-beneficiary-program",
    "novitas_provider": "https://www.novitas-solutions.com/SupportFiles/webFiles/NovExternal/forms/GI-Request-Part-B.html",
    "bcbstx_provider": "https://www.bcbstx.com/provider/claims/claims-eligibility/ivr",
    "wellcare_tx_medicare_provider": "https://tag.wellcare.com/-/media/pdfs/texas/provider/tx_care_provider_qrg_2026_r.ashx",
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


def for_scope(payer: dict, payload: dict, gaps: set[str]) -> list[dict]:
    """Return approved source identifiers and rules, with no member content."""
    from app.insurance import commercial, stedi_payers

    route = str(payer.get("primaryPayerId") or payer.get("stediId") or "")
    product = commercial.plan_details(payload)
    names = " ".join(product.get("names") or []).casefold()
    rules = []
    if "secondary_coverage" in gaps:
        rules.append(("stedi_cob", "Verify payer order and recheck the identified secondary policy for the exact service. Stedi COB primacy does not determine residual patient liability. Ignore secondary rows ending before the visit."))
        if stedi_payers.original_medicare_route(payer):
            rules.append(("cms_medigap", "Standard Plan G does not pay the Part B deductible. Verify the exact policy and distinguish high-deductible variants."))
    if "billing_protection" in gaps or "payer_allowance" in gaps:
        rules.extend((("cms_balances", "Evaluate whether the facility, service and visit are protected before considering any amount over an out-of-network allowance."),
                      ("texas_balances", "Check Texas protection, plan jurisdiction and any valid, visit-specific exception. A quoted allowance alone does not permit balance billing.")))
        if stedi_payers.original_medicare_route(payer):
            rules.append(("cms_qmb", "Current QMB prevents collection of Medicare deductibles, copays and coinsurance. Historical QMB requires dated clearance."))
    if route == "84980" and "service_coverage" in gaps:
        rules.append(("bcbstx_provider", "A covered office specialist visit does not establish MRI benefits. Request the diagnostic service category and exact CPT/POS. Keep any BlueCard reference fee designated as an estimate."))
    if route == "60054" and ("payer_requirements" in gaps or "provider_network" in gaps):
        rules.append(("aetna_provider", "Verify exact Aetna medical product and specialty POS. Apply applicable clinic contract referral requirements before quoting or collecting a copay."))
    if route == "87726" and "choice plus" in names and gaps & {"deductible", "out_of_pocket", "cost_sharing"}:
        rules.append(("stedi_aaa", "Choice Plus may return household accumulators in the medical response and different diagnostic cost sharing in a service response. Tie both to the same group, provider and visit date."))
    return [{"source": source, "rule": text} for source, text in rules]
