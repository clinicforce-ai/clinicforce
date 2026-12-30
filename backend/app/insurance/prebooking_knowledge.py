"""Versioned payer and gateway guidance shipped with the runtime."""
VERSION = "2026-12-22.1"

# Every linked financial or operational claim has a narrow production rule.
# These source URLs do not authorize patient disclosure to a public endpoint.
SOURCES = {
    "stedi_cob": "https://www.stedi.com/docs/healthcare/api-reference/post-coordination-of-benefits",
    "cms_medigap": "https://www.medicare.gov/health-drug-plans/medigap/basics/compare-plan-benefits",
    "cms_balances": "https://www.cms.gov/initiatives/your-patient-rights/medical-bill-rights/know-your-rights/insurance",
    "texas_balances": "https://www.tdi.texas.gov/medical-billing/index.html",
    "stedi_aaa": "https://www.stedi.com/docs/healthcare/eligibility-troubleshooting",
    "stedi_discovery": "https://www.stedi.com/docs/healthcare/insurance-discovery",
    "cms_hets": "https://www.cms.gov/files/document/hets2026-4-hets-270-271-companion-guide-v16-0.pdf",
    "tmhp_acute": "https://www.tmhp.com/sites/default/files/file-library/edi/acute-care-companion-guides/media/D00016_270_271_Acute_Care_Companion_Guide.pdf",
    "tmhp_tiers": "https://www.tmhp.com/sites/default/files/file-library/edi/D00026_270_271_Medicaid_CHIP_Eligibility_Companion_Guide.pdf",
    "tmhp_provider": "https://www.tmhp.com/contact",
    "cms_ma_qmb": "https://www.cms.gov/files/document/qmbbillingprohibitionremindermemo.pdf",
    "cms_qmb_era": "https://www.cms.gov/medicare-medicaid-coordination/medicare-and-medicaid-coordination/medicare-medicaid-coordination-office/downloads/qmbraandeobmemo04032018.pdf",
    "cms_qmb": "https://www.cms.gov/medicare/medicaid-coordination/about/qualified-medicare-beneficiary-program",
    "novitas_provider": "https://www.novitas-solutions.com/SupportFiles/webFiles/NovExternal/forms/GI-Request-Part-B.html",
    "bcbstx_provider": "https://www.bcbstx.com/provider/claims/claims-eligibility/ivr",
    "wellcare_tx_medicare_provider": "https://tag.wellcare.com/-/media/pdfs/texas/provider/tx_care_provider_qrg_2026_r.ashx",
    "uhc_variable_copay": "https://www.surest.com/resources/variablecopay-edicompanionguide.pdf#page=3",
    "uhc_member_collection": "https://www.uhcprovider.com/content/dam/provider/docs/public/admin-guides/2026-UHC-Administrative-Guide.pdf#page=170",
    "cigna_member_collection": "https://static.cigna.com/assets/chcp/resourceLibrary/medicalResourcesList/medicalPlansAndProduct/medicalPlansProductsOpenAccessPlusOapInNetwork.html",
    "cigna_virtual_care_r31": "https://static.cigna.com/assets/chcp/secure/pdf/resourceLibrary/clinReimPolsModifiers/R31_Virtual_Care.pdf#page=2",
    "aetna_member_collection": "https://www.aetna.com/content/dam/aetna/pdfs/aetnacom/health-care-professionals/office_manual_hcp.pdf#page=22",
    "aetna_provider": "https://www.aetna.com/health-care-professionals/claims-payment-reimbursement/electronic-transaction-tools.html",
}

_RULES = {
    "patient_identity": ("stedi_aaa", "stedi_discovery"),
    "dependent_identity": ("stedi_aaa", "stedi_discovery"),
    "payer_route": ("stedi_aaa", "stedi_discovery"),
    "provider_access": ("stedi_aaa",),
    "billing_protection": ("cms_qmb", "cms_hets", "cms_ma_qmb", "cms_qmb_era", "tmhp_acute", "tmhp_tiers", "tmhp_provider"),
}


# Versioned provider obligations, corroborated by the clinic's current signed
# agreements and the published provider guidance.
_MEMBER_ESTIMATE_ROUTES = {"87726": "uhc_member_collection", "KMQTZ": "uhc_member_collection",
                           "60054": "aetna_member_collection", "62308": "cigna_member_collection"}
_MEMBER_ESTIMATE_RULES = {
    "uhc_member_collection": "At service, collect verified copays or a supported good-faith estimate of member responsibility. Verify the applicable out-of-pocket limit. Reconcile and refund any excess after the claim.",
    "aetna_member_collection": "The applicable clinic agreement limits covered-service member charges to the member's copays, coinsurance and deductibles. Establish the applicable cost sharing before collecting. Reconcile and refund any excess after the claim.",
    "cigna_member_collection": "The current clinic Cigna agreement prohibits deposits for covered services and limits participant charges to applicable cost sharing under its administrative guidelines. Confirm the applicable plan and cost sharing and obtain an Explanation of Estimate where required. Retain other approved fee information for planning.",
}


def _member_estimate_rule(payer: dict) -> str | None:
    from app.insurance import aetna_fees, payer_fees
    for route in (payer.get("primaryPayerId"), payer.get("stediId")):
        if source := _MEMBER_ESTIMATE_ROUTES.get(str(route or "").upper()):
            return source
    name = str(payer.get("displayName") or "")
    family = payer_fees.payer_key(name)
    if family in {"uhc", "cigna"}:
        return family + "_member_collection"
    if aetna_fees.is_aetna_payer(name):
        return "aetna_member_collection"
    return None


def member_estimate_source(payer: dict) -> str | None:
    """Require a supported member-responsibility estimate before a fee-only advance."""
    return SOURCES.get(_member_estimate_rule(payer))


def reference_member_estimate_allowed(payer: dict, rate_bases: list[str]) -> bool:
    """A scoped member estimate can meet a documented good-faith estimate rule."""
    from app.insurance.prebooking_invariants import _EXACT_RATE_BASES

    rule = _member_estimate_rule(payer)
    if rule is None:
        return True
    # Current matched negotiated public rates and recent comparable adjudicated
    # allowances can supplement the exact amounts for this good-faith calculation.
    # General Medicare or cash schedules are comparable fee references.
    if rule == "uhc_member_collection":
        return bool(rate_bases and set(rate_bases) <= _EXACT_RATE_BASES | {"tic_published_reference", "historical_adjudicated_reference"})
    return False


def nmct_blue_cross_member_share(payer: dict, practice_id: str, network: str | None) -> bool:
    """Apply the signed NMCT Texas Professional agreement, §2.10.0, to participating care."""
    from app.insurance import identity, network_participation
    from app.insurance.requirements.bcbstx_ppo import PAYER_NAMES

    return (network == "in_network" and network_participation.is_nmct_practice(practice_id)
            and ("84980" in {payer.get("stediId"), payer.get("primaryPayerId")}
                 or identity.normalized(payer.get("displayName")) in PAYER_NAMES))


def facts(reason: str | None, *, original_medicare: bool = False) -> dict:
    rules = list(_RULES.get(reason, ()))
    if original_medicare:
        rules.append("cms_hets")
    return {"payer_knowledge_version": VERSION, "applicable_payer_rules": sorted(set(rules))}


def for_scope(payer: dict, payload: dict, gaps: set[str], *, practice_id: str = "", network: str | None = None,
              pos: str | None = None, telehealth_modality: str | None = None) -> list[dict]:
    """Return approved source identifiers and rules, with no member content."""
    from app.insurance import commercial, stedi_payers

    route = str(payer.get("primaryPayerId") or payer.get("stediId") or "")
    product = commercial.plan_details(payload)
    names = " ".join(product.get("names") or []).casefold()
    rules = []
    if stedi_payers.original_medicare_route(payer) and gaps & {"visit_date", "deductible", "cost_sharing"}:
        rules.append(("cms_hets", "HETS can confirm entitlement for a future service date before CMS publishes that year's financial data. "
                      "An active Part B status on the requested date does not establish a remaining deductible or coinsurance. "
                      "If the future-year financial rows are absent, preserve the coverage and exact financial gaps, and recheck when applicable annual terms are available."))
    if "secondary_coverage" in gaps:
        rules.append(("stedi_cob", "Verify payer order and recheck the identified secondary policy for the exact service. Stedi COB primacy does not determine residual patient liability. Ignore secondary rows ending before the visit."))
        if stedi_payers.original_medicare_route(payer):
            rules.append(("cms_medigap", "Standard Plan G does not pay the Part B deductible. Verify the exact policy and distinguish high-deductible variants."))
    if "billing_protection" in gaps or "payer_allowance" in gaps:
        rules.extend((("cms_balances", "Evaluate whether the facility, service and visit are protected before considering any amount over an out-of-network allowance."),
                      ("texas_balances", "Check Texas protection, plan jurisdiction and any valid, visit-specific exception. A quoted allowance alone does not permit balance billing.")))
        from app.insurance.prebooking_cash import public_program_reported
        if stedi_payers.original_medicare_route(payer) or public_program_reported(payload, product):
            rules.append(("cms_qmb", "Current QMB prevents collection of Medicare deductibles, copays and coinsurance. Use applicable HETS enrollment dates and the original 270 scope; complete active Part B evidence with no QMB periods can clear protection. Historical QMB requires dated clearance."))
            rules.extend([("tmhp_acute", "Investigate the supported Texas Acute eligibility route only with a verified state PCN. Explicit dated QMB/MQMB is protective; generic QM or no response is insufficient."),
                          ("tmhp_tiers", "Texas TP24 indicates QMB, TP23 SLMB, TP25 QDWI and TP26 QI. A comprehensive TIERS route is not currently established in Stedi."),
                          ("cms_ma_qmb", "For unresolved Medicare Advantage protection ask the plan for the member's current Medicaid/QMB status code and dates."),
                          ("cms_qmb_era", "An exact service-date QMB RARC is protection evidence; prior claims or missing RARCs cannot establish current non-QMB status.")])
    if route == "84980" and "service_coverage" in gaps:
        rules.append(("bcbstx_provider", "A covered office specialist visit does not establish MRI benefits. Request the diagnostic service category and exact CPT/POS. Keep any BlueCard reference fee designated as an estimate."))
    if route == "60054" and ("payer_requirements" in gaps or "provider_network" in gaps):
        rules.append(("aetna_provider", "Verify exact Aetna medical product and specialty POS. Track referral requirements for scheduling. Check whether the plan makes the copay conditional on approval."))
    if (collection_rule := _member_estimate_rule(payer)) and gaps & {"deductible", "out_of_pocket", "cost_sharing", "clinic_collection_policy", "plan_product", "payer_cost_estimator"}:
        rules.append((collection_rule, _MEMBER_ESTIMATE_RULES[collection_rule]))
    if ("62308" in {payer.get("stediId"), payer.get("primaryPayerId")} and pos == "10"
            and telehealth_modality == "audio_video" and gaps & {"plan_product", "provider_network", "cost_sharing", "service_coverage", "payer_allowance", "clinic_rate"}):
        rules.append(("cigna_virtual_care_r31", "For applicable Cigna Commercial direct medical video visits, policy R31 requests billing POS 02 and a qualifying modifier. "
                      "Confirm the member's plan, applicable billing code and modifier, provider participation and virtual cost sharing. Check for superseding plan, contract or state rules and vendor care. "
                      "Preserve the patient's actual home setting and do not change inquiry POS or infer liability or collection authority from this reimbursement guidance."))
    if nmct_blue_cross_member_share(payer, practice_id, network) and gaps & {"cost_sharing", "deductible", "out_of_pocket", "clinic_rate"}:
        rules.append(("nmct_bcbstx_signed_agreement_2_10_0", "The clinic's signed Texas Professional agreement restricts covered-service collection to outstanding member cost sharing. Verify the applicable copay or contracted allowance and financial terms. Keep fee references for planning."))
    if "cost_sharing" in gaps:
        from app.insurance import prebooking_variable_copay
        if prebooking_variable_copay.needs_proof(payload):
            rules.append(("uhc_variable_copay", "This documented variable-copay protocol distinguishes an exact practitioner-specific ordinary copay from minimum and maximum ranges. Verify the exact individual practitioner request and response, service scope, network, date and raw quantity qualifiers before choosing an amount."))
    if route == "87726" and "choice plus" in names and gaps & {"deductible", "out_of_pocket", "cost_sharing"}:
        rules.append(("stedi_aaa", "Choice Plus may return household accumulators in the medical response and different diagnostic cost sharing in a service response. Tie both to the same group, provider and visit date."))
    return [{"source": source, "rule": text} for source, text in rules]
