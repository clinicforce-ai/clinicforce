"""Verified published payer rules used by the shared requirement evaluator.
Workbook rows remain research leads; this catalogue is scoped to the checked
source version and date, never member approval.
"""
from __future__ import annotations
import re
from app.insurance import cpt_rules, stedi_cpt_authorization
from app.insurance.identity import generic_plan_label, payer_identity_verified
from app.insurance.library_network_exclusions import product_kind
from app.insurance.published_plan_benefits import uhc_qmb_patient_applies
from app.insurance.requirements.evidence import _key
from app.insurance.requirements.aetna_choice_pos_ii import prior_date_office
from app.insurance.requirements.aetna_value_plus import office_99213 as aetna_value_plus_office, esa_ppo_office_referral
from app.insurance.requirements.uhc_choice_plus import UHC_TEXAS_CHOICE_PLUS_SOURCE, _uhc_choice_plus_referral
from app.insurance.requirements.uhc_texas import decision as uhc_tx_qmb_office_decision, UHC_TX_MA_REFERRAL_SOURCE
from app.insurance.requirements.fep_sources import FEP_PSHB_2026_SOURCE, FEP_STANDARD_2026_SOURCE
from app.insurance.requirements import bcbstx_ppo
BCBSTX_PAYER_NAMES = bcbstx_ppo.PAYER_NAMES
# Saved estimates re-evaluate requirement decisions when a published rule changes.
PUBLISHED_RULESET_VERSION = '2026-12-21-bcbstx-office-referral-v27'
BLUECARD_PPO_REFERRAL_SOURCE = {
    'label': 'BCBSTX BlueCard provider manual, PPO definition',
    'url': 'https://www.bcbstx.com/content/dam/hcsc/docs/provider/tx/claims/bluecard/bluecard-program-prov-manual.pdf',
    'source_version': 'June 2026 manual, PPO definition p. 66', 'verified_at': '2026-12-21',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
BLUECARD_PA_SOURCE = {
    'label': 'BCBSTX BlueCard prior authorization requirements',
    'url': 'https://www.bcbstx.com/provider/claims/claims-eligibility/bluecard-preauth',
    'source_version': 'Provider requirements checked November 2026', 'verified_at': '2026-11-03',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
HUMANA_VALUE_CHOICE_057_SOURCE = {
    'label': '2026 Humana Value Choice (PPO) H7617-057 Summary of Benefits',
    'url': 'https://assets.humana.com/is/content/humana/H7617057000SB26pdf',
    'source_version': '2026 H7617-057 summary', 'verified_at': '2026-10-29',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
HUMANA_2026_MA_PAL = {
    'label': 'Humana Medicare Advantage and D-SNP Prior Authorization and Notification List',
    'url': 'https://assets.humana.com/is/content/humana/FINAL_Medicare%20and%20DSNP%20Prior%20Authorization%20and%20Notification%20List%20-%207-1-2026pdf',
    'source_version': 'July 1, 2026 list, revised October 1, 2026', 'verified_at': '2026-10-29',
    'effective_from': '2026-10-01', 'effective_to': '2026-12-31',
}
UHC_GROUP_PPO_OON_SOURCE = {
    'label': 'UnitedHealthcare Group Medicare Advantage PPO out-of-network provider guide',
    'url': 'https://www.uhcprovider.com/content/dam/provider/docs/public/health-plans/UHC-Group-Med_Adv-OON-Care-Provider_QRG.pdf',
    'source_version': 'PCA-1-26-00083, 2026', 'verified_at': '2026-10-27',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
UHC_GROUP_13705_DIAGNOSTIC_PA_SOURCE = {
    'label': 'Clinic-confirmed UHC Group PPO diagnostic CPT authorization decision',
    'url': 'https://www.uhcprovider.com/content/dam/provider/docs/public/prior-auth/pa-requirements/medicare/Med-Adv-Dual-Eff-10-1-26.pdf',
    'source_version': 'Clinic confirmation for CPT 95908, 95861 and 95886, received 2026-10-26',
    'verified_at': '2026-10-26', 'effective_from': '2026-10-26', 'effective_to': '2026-12-31',
}
UHC_LPPO_DIAGNOSTIC_PA_SOURCE = {
    'label': 'Clinic-confirmed UHC LPPO diagnostic CPT authorization decision',
    'source_version': 'Clinic confirmation for CPT 95908 and 95886, received 2026-10-27',
    'verified_at': '2026-10-27', 'effective_from': '2026-10-27', 'effective_to': '2026-12-31',
}
UHC_MA_PPO_REFERRAL_SOURCE = {
    'label': '2026 UnitedHealthcare Care Provider Administrative Guide, Medicare Advantage PPO referrals',
    'url': 'https://www.uhcprovider.com/content/dam/provider/docs/public/admin-guides/2026-UHC-Administrative-Guide.pdf',
    'source_version': '2026 administrative guide', 'verified_at': '2026-10-21',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
UHC_MA_2026_AUTH_SOURCE = {
    'label': 'UnitedHealthcare Medicare Advantage prior authorization requirements, effective October 1, 2026',
    'url': 'https://www.uhcprovider.com/content/dam/provider/docs/public/prior-auth/pa-requirements/medicare/Med-Adv-Dual-Eff-10-1-26.pdf',
    'source_version': 'PCA-4-26-00416, effective 2026-10-01',
    'verified_at': '2026-10-21',
    'effective_from': '2026-10-01', 'effective_to': '2026-12-31',
}
UHC_2026_GUIDE = {
    'label': 'UnitedHealthcare 2026 administrative guide, commercial product and Medicare PPO referral tables',
    'url': 'https://www.uhcprovider.com/content/dam/provider/docs/public/admin-guides/2026-UHC-Administrative-Guide.pdf',
    'source_version': '2026 administrative guide', 'verified_at': '2026-10-21',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
UHC_COMMERCIAL_OFFICE_2026_PA = {
    'label': 'UnitedHealthcare commercial prior authorization requirements, November 2026',
    'url': 'https://www.uhcprovider.com/content/dam/provider/docs/public/prior-auth/pa-requirements/commercial/UHC-Commercial-PA-Requirements-11-2026.pdf',
    'source_version': 'November 1, 2026 list; CPT 99203 and 99213 absent', 'verified_at': '2026-11-13',
    'effective_from': '2026-11-01', 'effective_to': '2026-12-31',
}
UHC_COMMERCIAL_2026_PA = {
    'label': 'UnitedHealthcare commercial prior authorization list, transplant evaluation row',
    'url': 'https://www.uhcprovider.com/content/dam/provider/docs/public/prior-auth/pa-requirements/commercial/UHC-Commercial-PA-Requirements-10-2026.pdf',
    'source_version': 'PCA-1-26-00657, effective 2026-10-01',
    'verified_at': '2026-10-21', 'effective_from': '2026-10-01',
    'effective_to': '2026-12-31',
}
CIGNA_REFERRAL_SOURCE = {
    'label': 'Cigna plan and specialist referral guidance',
    'url': 'https://www.cigna.com/legal/members/member-rights-and-responsibilities/cigna-health-care-policies',
    'source_version': 'Provider plan guidance, checked 2026-10-21',
    'verified_at': '2026-10-21', 'effective_from': '2026-01-01',
    'effective_to': '2026-12-31',
}
BCBSTX_2026_REFERRAL_SOURCE = {
    'label': 'BCBSTX 2026 Blue Choice PPO and Blue Essentials specialist referral comparison',
    'url': 'https://www.bcbstx.com/docs/provider/tx/standards/manuals/ppo-provider-manual/ppo-secd-referral.pdf',
    'source_version': 'Blue Choice PPO provider manual referral section, checked 2026-10-21',
    'verified_at': '2026-10-21', 'effective_from': '2026-07-01',
    'effective_to': '2027-06-30',
}
BCBSTX_PPO_REFERRAL_SOURCE = {
    'label': 'BCBSTX PPO referral guidance',
    'url': 'https://www.bcbstx.com/docs/provider/tx/standards/manuals/ppo-provider-manual/ppo-secb-a-network-id.pdf',
    'source_version': 'PPO Provider Manual Section B(a), updated 11-11-2025; checked 2026-12-21',
    'verified_at': '2026-10-26', 'effective_from': '2026-10-26',
    'effective_to': '2026-12-31',
}
BCBSTX_PPO_99213_AUTH_SOURCE = {
    'label': 'Clinic-confirmed BCBSTX PPO CPT 99213 office authorization rule',
    'source_version': 'Clinic confirmation received 2026-10-26',
    'verified_at': '2026-10-26', 'effective_from': '2026-10-26',
    'effective_to': '2026-12-31',
}
PRUDENT_BUYER_99203_SOURCE = {
    'label': 'Clinic-confirmed Prudent Buyer PPO CPT 99203 office requirement', 'source_version': 'Clinic confirmation received 2026-11-06',
    'verified_at': '2026-11-06', 'effective_from': '2026-11-06', 'effective_to': '2026-12-31'}
CIGNA_2026_PA_SOURCE = {
    'label': 'Cigna Master Precertification List, J0585, 64612 and 64615',
    'url': 'https://www.cigna.com/static/www-cigna-com/docs/master-precertification-list-for-providers.pdf',
    'source_version': 'July 2026 Master Precertification List', 'verified_at': '2026-10-21',
    'effective_from': '2026-07-01', 'effective_to': '2026-12-31',
}
CIGNA_OAP_DIAGNOSTIC_PA_SOURCE = {
    'label': 'Cigna 2026 Master Precertification List, diagnostic and office CPT review',
    'url': CIGNA_2026_PA_SOURCE['url'],
    'source_version': '2026 list checked 2026-10-27', 'verified_at': '2026-10-27',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
AETNA_OPEN_ACCESS_SOURCE = {
    'label': 'Aetna benefits product guide, Open Access Managed Choice POS referrals',
    'url': 'https://www.aetna.com/document-library/healthcare-professionals/documents-forms/benefits-product-guide.pdf',
    'source_version': 'Product guide dated September 2025, checked 2026-10-23',
    'verified_at': '2026-10-23', 'effective_from': '2026-10-01', 'effective_to': '2026-12-31',
}
AETNA_CHOICE_POS_II_SOURCE = {
    'label': 'Aetna benefits product guide, Choice POS II specialist referrals',
    'url': 'https://www.aetna.com/document-library/healthcare-professionals/documents-forms/benefits-product-guide.pdf',
    'source_version': 'Product guide checked 2026-11-15', 'verified_at': '2026-11-15',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
AETNA_MEDICARE_PPO_REFERRAL_SOURCE = {
    'label': 'Aetna Medicare PPO specialist referral guidance',
    'url': 'https://www.aetna.com/content/dam/aetna/pdfs/aetnacom/healthcare-professionals/assets/documents/Aetna-Medicare-PPO-Plans.pdf',
    'source_version': 'March 2026 provider guide, checked 2026-11-16', 'verified_at': '2026-11-16',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
AETNA_PPO_REFERRAL_SOURCE = {
    'label': 'Aetna medical PPO specialist access guidance',
    'url': 'https://www.aetna.com/health-guide/hmo-pos-ppo-hdhp-whats-the-difference.html',
    'source_version': 'PPO guide checked 2026-10-30', 'verified_at': '2026-10-30',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
AETNA_2026_PRECERT_SOURCE = {
    'label': 'Aetna 2026 participating-provider precertification list and code search',
    'url': 'https://www.aetna.com/health-care-professionals/precertification/precertification-lists.html',
    'source_version': '2026 list checked 2026-10-28', 'verified_at': '2026-10-28',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
AETNA_2026_OFFICE_PRECERT_SOURCE = {
    'label': 'Aetna 2026 participating-provider precertification list, November edition',
    'url': 'https://www.aetna.com/content/dam/aetna/pdfs/aetnacom/healthcare-professionals/2026_Precert_List.pdf',
    'source_version': 'November 1, 2026 list checked 2026-11-16', 'verified_at': '2026-11-16',
    'effective_from': '2026-11-01', 'effective_to': '2026-12-31',
}
MEDICARE_REFERRAL_SOURCE = {
    'label': 'Medicare.gov Original Medicare specialist access and prior authorization guidance',
    'url': 'https://www.medicare.gov/basics/get-started-with-medicare/get-more-coverage/your-coverage-options/compare-original-medicare-medicare-advantage',
    'source_version': 'Original Medicare coverage comparison, checked 2026-11-19',
    'verified_at': '2026-11-19', 'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
MEDICARE_OPD_PA_SOURCE = {
    'label': 'CMS Original Medicare hospital outpatient department botulinum toxin prior authorization program',
    'url': 'https://www.cms.gov/files/document/opd-services-require-prior-authorization.pdf',
    'source_version': 'CMS OPD services list, checked 2026-10-21',
    'verified_at': '2026-10-21', 'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
MEDICARE_EMG_LCD_SOURCE = {
    'label': 'CMS EMG and nerve conduction study LCD L34859, medical necessity and frequency',
    'url': 'https://www.cms.gov/medicare-coverage-database/view/lcd.aspx?lcdid=34859',
    'source_version': 'LCD L34859, checked 2026-10-21', 'verified_at': '2026-10-21',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
BCBSTX_2026_PA_SOURCE = {
    'label': 'BCBSTX 2026 commercial prior authorization code list, product and ASO exceptions',
    'url': 'https://www.bcbstx.com/docs/provider/tx/claims/prior-authorization/pa-codes-fully-insured-certain-aso-01012026-tx.pdf',
    'source_version': '2026 code list, updated October 2026', 'verified_at': '2026-10-21',
    'effective_from': '2026-01-01', 'effective_to': '2026-12-31',
}
def _published_rule(kind: str, result: dict, context: dict, plans: list[str], codes: set[str]) -> dict | None:
    """Promote only independently checked, exact-scope research from the matrix."""
    benefits = result.get('benefits') or {}
    identity = result.get('identity') or benefits.get('identity') or {}
    day = str(context.get('service_date') or '')
    payer_names = context.get('payer_names') or set()
    bcbstx_plus_surname_warning = bcbstx_ppo.bound_plus_surname_warning(
        identity, benefits, context, plans, codes, payer_names)
    prior_date_aetna_choice = prior_date_office(result, context, plans, codes)
    value_plus_office = aetna_value_plus_office(result, context, plans, codes)
    esa_office_referral = kind == 'referral' and esa_ppo_office_referral(result, context, plans, codes)
    same_day_bcbstx_visit = bcbstx_ppo.same_day_visit(kind, result, benefits, context, codes, payer_names)
    qmb_office = uhc_tx_qmb_office_decision(kind, benefits, codes, context)
    same_day_uhc_lppo_office = (
        benefits.get('service_date_matches') is None
        and benefits.get('network_status') == 'in_network'
        and stedi_cpt_authorization.coverage_period_allows(benefits, day)
        and str(context.get('pos') or '') == '11'
        and bool({'unitedhealthcare', 'uhc'} & payer_names)
        and codes <= {str(n) for n in (*range(99202, 99205), *range(99212, 99216))}
        and any(_key(plan).startswith('lppounitedhealthcaregroupmedicareadvantagepp') for plan in plans)
    )
    if (not codes or not '2026-01-01' <= day <= '2026-12-31'
            or benefits.get('active') is not True
            or not (stedi_cpt_authorization.visit_coverage_bound(benefits, day)
                    or same_day_bcbstx_visit or same_day_uhc_lppo_office or prior_date_aetna_choice or value_plus_office or esa_office_referral or (qmb_office and uhc_qmb_patient_applies(benefits, day, False)))
            or not (payer_identity_verified(identity) or bcbstx_plus_surname_warning)
            or not result.get('benefit_source')
            or not context.get('member_id')):
        return None
    exact = {_key(plan).removeprefix('unitedhealthcare').removeprefix('uhc')
             for plan in plans if not generic_plan_label(plan)}
    product = next(iter(exact), '') if len(exact) <= 1 else ''
    names = context.get('payer_names') or set()
    cigna_oap = (product in {'openaccessplus', 'cignaopenaccessplus'}
                 or len(exact) == 1 and any(re.search(r'\bOAP\b', str(plan or ''), re.I) for plan in plans))
    in_network = benefits.get('network_status') == 'in_network'
    family = {cpt_rules.service_definition(code)['family'] for code in codes}
    office = family == {'office_consultation'}
    def rule(status: str, reason: str, source: dict, *, check: bool = False,
             source_type: str = 'official_published_rule') -> dict:
        return {'status': status, 'reason': reason, 'sources': [{**source, 'source_type': source_type}],
                'member_specific_check': check,
                'applicable_scope': {'payer_product': next((p for p in plans if _key(p).endswith(product)), product),
                                     'codes': sorted(codes), 'service_categories': sorted(family),
                                     'units_by_code': {str(row.get('code') or '').upper(): row.get('units') for row in result.get('codes') or []},
                                     'indication': context.get('indication'), 'diagnoses': context.get('diagnoses'),
                                     'network_tier': benefits.get('network_status'),
                                     'rendering_npi': context.get('rendering_npi'),
                                     'billing_npi': context.get('billing_npi'), 'tin': context.get('tin'),
                                     'location_id': context.get('location_id'),
                                     'place_of_service': context.get('pos'),
                                     'service_date': day}}
    if qmb_office:
        return rule(*qmb_office, check=True)
    if prior_date_aetna_choice:
        if kind == 'referral':
            return rule('Not required', 'Choice POS II permits direct specialist office visits under the published product rule. Confirm the member terms and visit-date coverage.', AETNA_CHOICE_POS_II_SOURCE, check=True)
        code = next(iter(codes))
        return rule('Not required', f'Routine office CPT {code} is absent from Aetna’s November 2026 participating-provider precertification list. Confirm member or delegated exceptions.', AETNA_2026_OFFICE_PRECERT_SOURCE, check=True)
    if esa_office_referral:
        return rule('Not required', 'Aetna Medicare ESA PPO permits direct specialist office visits without a referral.', AETNA_MEDICARE_PPO_REFERRAL_SOURCE, check=not in_network or benefits.get('service_date_matches') is False)
    if value_plus_office:
        if kind == 'referral':
            return rule('Not required', 'Aetna Medicare PPO specialist office visits do not require a referral' + (' in the covered in-network scenario; provider tier remains unresolved.' if not in_network else '.'), AETNA_MEDICARE_PPO_REFERRAL_SOURCE, check=not in_network)
        return rule('Not required', 'Routine CPT 99213 is absent from Aetna’s November 2026 participating-provider precertification list' + ('; this in-network planning decision remains conditional on the unresolved provider tier.' if not in_network else '.'), AETNA_2026_OFFICE_PRECERT_SOURCE, check=not in_network)
    bluecard_ppo_office = (kind in {'referral', 'authorization'} and in_network and office
        and str(context.get('pos') or '') == '11' and names & BCBSTX_PAYER_NAMES
        and len(plans) == 1 and (len(exact) == 1 and re.search(r'\bPPO\b', plans[0], re.I)
            and re.search(r'\b(?:ALTNET|BlueCard)\b', plans[0], re.I)
            or kind == 'referral' and (_key(plans[0]) in {'preferredproviderorgppo', 'preferredproviderorganizationppo'} or (benefits.get('plan_details') or {}).get('verified_card_network') == 'BlueCard PPO'))
        and bool((benefits.get('plan_details') or {}).get('verification_payer')))
    prudent_buyer_99203 = (in_network and office and codes == {'99203'}
        and str(context.get('pos') or '') == '11' and bool(context.get('rendering_npi'))
        and names & BCBSTX_PAYER_NAMES and len(plans) == 1 and _key(plans[0]) == 'ppoprudentbuyerincentive'
        and str(context.get('group_number') or '') == '174302MCAF'
        and '2026-11-06' <= day <= '2026-12-31')
    if prudent_buyer_99203:
        return rule('Not required', 'Clinic-confirmed CPT 99203 physician-office rule for this Prudent Buyer PPO group.',
                    PRUDENT_BUYER_99203_SOURCE, source_type='clinic_confirmation')
    choice_plus_99213 = (in_network and office and codes == {'99213'}
        and str(context.get('pos') or '') in {'10', '11'}
        and bool({'unitedhealthcare', 'uhc'} & names)
        and len(plans) == 1 and product in {'choiceplus', 'poschoiceplus'}
        and day >= '2026-11-01')
    if choice_plus_99213:
        if kind == 'referral':
            return rule('Not required', 'UnitedHealthcare Texas Choice Plus permits a direct specialist visit without a PCP referral.', UHC_TEXAS_CHOICE_PLUS_SOURCE)
        return rule('Not required', 'CPT 99213 is absent from the November 2026 UnitedHealthcare commercial prior authorization requirements for participating office providers.', UHC_COMMERCIAL_OFFICE_2026_PA)
    choice_epo_99203 = (in_network and office and codes == {'99203'}
        and str(context.get('pos') or '') == '11'
        and bool({'unitedhealthcare', 'uhc'} & names)
        and len(plans) == 1 and product == 'choiceepo'
        and day >= '2026-11-01')
    if choice_epo_99203:
        if kind == 'referral':
            return rule('Not required', 'The 2026 UnitedHealthcare Choice network permits a direct specialist office visit without a PCP referral.', UHC_2026_GUIDE)
        return rule('Not required', 'CPT 99203 is absent from the November 2026 UnitedHealthcare commercial prior authorization requirements for participating office providers.', UHC_COMMERCIAL_OFFICE_2026_PA)
    if bluecard_ppo_office:
        if kind == 'referral':
            return rule('Not required', 'This member product is labeled PPO; BlueCard PPO access does not require a PCP specialist referral.', BLUECARD_PPO_REFERRAL_SOURCE)
        return rule('Verification required', 'Check CPT-specific authorization with the member’s BlueCard home plan before the visit.', BLUECARD_PA_SOURCE, check=True)
    group_13705_diagnostics = (
        {'unitedhealthcare', 'uhc'} & names
        and str(context.get('group_number') or '') == '13705'
        and benefits.get('network_status') in {'in_network', 'out_of_network'}
        and any('groupmedicareadvantageppo' in _key(plan)
                or _key(plan).startswith('lppounitedhealthcaregroupmedicareadvantagepp')
                for plan in plans)
        and codes <= {'95908', '95861', '95886'}
    )
    lppo_diagnostics = (
        {'unitedhealthcare', 'uhc'} & names
        and str(context.get('group_number') or '') == '15725'
        and benefits.get('network_status') in {'in_network', 'out_of_network'}
        and any(_key(plan) in {'lppounitedhealthcaregroupmedicareadvantagepp',
                               'lppounitedhealthcaregroupmedicareadvantageppo'}
                for plan in (((result.get('plan_details') or {}).get('stedi') or {}).get('names') or []))
        and codes <= {'95908', '95886'}
    )
    if group_13705_diagnostics:
        product = 'groupmedicareadvantageppo'
        if kind == 'referral':
            source = UHC_GROUP_PPO_OON_SOURCE if not in_network else UHC_MA_PPO_REFERRAL_SOURCE
            return rule('Not required', 'This Group Medicare Advantage PPO diagnostic visit does not require a PCP specialist referral.', source)
        if kind == 'authorization' and day >= '2026-10-26':
            return rule('Not required', 'Clinic-confirmed decision for the selected diagnostic CPTs under this group plan.', UHC_GROUP_13705_DIAGNOSTIC_PA_SOURCE, source_type='clinic_confirmation')
    if lppo_diagnostics:
        product = 'lppounitedhealthcaregroupmedicareadvantagepp'
        if kind == 'referral':
            return rule('Not required', 'UnitedHealthcare Group Medicare Advantage PPO does not require a PCP specialist referral.', UHC_MA_PPO_REFERRAL_SOURCE)
        if kind == 'authorization' and day >= '2026-10-27':
            return rule('Not required', 'Clinic-confirmed decision for the selected diagnostic CPTs under this group plan.', UHC_LPPO_DIAGNOSTIC_PA_SOURCE, source_type='clinic_confirmation')
    aarp_lppo_office = (str(context.get('pos') or '') == '11' and office
        and codes <= {str(n) for n in (*range(99202, 99205), *range(99212, 99216))}
        and {'unitedhealthcare', 'uhc'} & names and len(exact) == 1
        and product in {'lppoaarpmedicareadvantagefromuhctx0006pp',
                        'lppoaarpmedicareadvantagefromuhctx0006ppo'})
    lppo_office = (in_network and str(context.get('pos') or '') == '11' and office
        and codes <= {str(n) for n in (*range(99202, 99205), *range(99212, 99216))}
        and {'unitedhealthcare', 'uhc'} & names and len(exact) == 1
        and product.startswith('lppounitedhealthcaregroupmedicareadvantagepp'))
    if lppo_office or aarp_lppo_office:
        if kind == 'referral':
            return rule('Not required', 'UnitedHealthcare Medicare Advantage PPO does not require a specialist referral.', UHC_MA_PPO_REFERRAL_SOURCE)
        if kind == 'authorization' and in_network and day >= '2026-10-01':
            return rule('Not required', 'The 2026 UnitedHealthcare Medicare Advantage participating-provider authorization list does not include these routine office E/M CPTs. Check delegated rules when applicable.', UHC_MA_2026_AUTH_SOURCE)
    lppo_biopsy = (in_network and str(context.get('pos') or '') == '11'
        and codes <= {'11104', '11105'} and bool(codes)
        and {'unitedhealthcare', 'uhc'} & names and len(exact) == 1
        and product.startswith('lppounitedhealthcaregroupmedicareadvantagepp'))
    if lppo_biopsy:
        if kind == 'referral':
            return rule('Not required', 'UnitedHealthcare Group Medicare Advantage PPO does not require a PCP specialist referral for this visit.', UHC_MA_PPO_REFERRAL_SOURCE)
        if kind == 'authorization' and day >= '2026-10-01':
            return rule('Verification required', 'CPT 11104/11105 is absent from the central October 2026 participating-provider list; confirm the member and any delegated authorization rule.', UHC_MA_2026_AUTH_SOURCE, check=True)
    bcbstx_ppo_follow_up = bcbstx_ppo.office_follow_up(exact, in_network, office, day, names, plans)
    bcbstx_ppo_testing = bool(codes & cpt_rules.NCS_CODES) and codes <= cpt_rules.NCS_CODES | cpt_rules.EMG_ADD_ONS and str(context.get('pos') or '') == '11' and bcbstx_ppo.office_follow_up(exact, in_network, True, day, names, plans)
    if kind == 'referral' and (bcbstx_ppo_follow_up and codes <= bcbstx_ppo.ROUTINE_OFFICE_CODES or bcbstx_ppo_testing):
        return rule('Not required', 'BCBSTX PPO permits direct access to in-network specialists without a PCP referral.', BCBSTX_PPO_REFERRAL_SOURCE)
    if kind == 'authorization' and bcbstx_ppo_testing and codes & cpt_rules.EMG_ADD_ONS:
        return rule('Verification required', 'The payer response leaves member-specific authorization for the selected electrodiagnostic tests unresolved.', bcbstx_ppo.NCS_AUTH_SOURCE, check=True)
    if kind == 'authorization' and bcbstx_ppo_testing:
        return rule('Verification required', 'The 2026 commercial lists omit the selected NCS code; the payer response does not identify the member-specific authorization requirement.', bcbstx_ppo.NCS_AUTH_SOURCE, check=True)
    aetna_plan = benefits.get('plan_details') or {}
    aetna_signature_diagnostics = (
        'aetna' in names and in_network and str(context.get('pos') or '') == '11'
        and aetna_plan.get('names') == ['Aetna Medicare Signature (PPO)']
        and aetna_plan.get('group_number') == '000003-TX'
        and aetna_plan.get('plan_number') == '000003-TX000006'
        and codes <= {'95908', '95886'})
    if aetna_signature_diagnostics:
        if kind == 'referral':
            return rule('Not required', 'This Aetna Medicare PPO permits direct specialist care without a PCP referral.', AETNA_MEDICARE_PPO_REFERRAL_SOURCE)
        return rule('Verification required', 'These diagnostic CPTs are not identified on the published precertification list; confirm the member-specific requirement in Aetna or Availity.', AETNA_2026_PRECERT_SOURCE, check=True)
    if ('aetna' in names and in_network and str(context.get('pos') or '') == '11'
            and product == 'oxyppowithrx' and codes == {'99204'}):
        if kind == 'referral':
            return rule('Not required', 'Aetna PPO guidance permits direct specialist office visits without a PCP referral.', AETNA_PPO_REFERRAL_SOURCE)
        return rule('Not required', 'Routine office CPT 99204 is absent from Aetna’s 2026 participating-provider precertification list.', AETNA_2026_OFFICE_PRECERT_SOURCE)
    if (bcbstx_ppo_follow_up and kind == 'authorization' and len(codes) == 1 and codes <= bcbstx_ppo.ROUTINE_OFFICE_CODES
            and (codes <= {'99213', '99214'} or day >= '2026-11-29') and str(context.get('pos') or '') == '11'):
        code = next(iter(codes))
        product = bcbstx_ppo.member_product_key(plans, exact)
        source = (BCBSTX_PPO_99213_AUTH_SOURCE if code == '99213' else bcbstx_ppo.AUTH_SOURCE_99214
                  if code == '99214' else bcbstx_ppo.ROUTINE_OFFICE_AUTH_SOURCE)
        return rule('Not required', f'Clinic-confirmed BCBSTX PPO rule: CPT {code} alone does not require prior authorization for an in-network physician-office visit.',
                    source, source_type='clinic_confirmation')
    if len(exact) != 1 and benefits.get('original_medicare') is not True:
        return None
    if product == 'humanavaluechoiceppoh7617057' and 'humana' in names:
        if kind == 'referral' and office and codes <= {'99202', '99203', '99204', '99205', '99212', '99213', '99214', '99215'}:
            return rule('Not required', 'This PPO permits direct specialist visits without a PCP referral.', HUMANA_VALUE_CHOICE_057_SOURCE)
        if (kind == 'authorization' and office and codes <= {'99202', '99203', '99204', '99205', '99212', '99213', '99214', '99215'}
                and str(context.get('pos') or '') == '11' and day >= '2026-10-01'):
            return rule('Not required', 'Routine office E/M is absent from the current Medicare Advantage prior authorization list; additional services need separate review.', HUMANA_2026_MA_PAL)
    if product in {'fepbluebasicpshb', 'fepbluestandardfehb'}:
        source = FEP_PSHB_2026_SOURCE if product == 'fepbluebasicpshb' else FEP_STANDARD_2026_SOURCE
        if kind == 'referral':
            return rule('Not required', 'The 2026 FEP Service Benefit Plan does not require a PCP referral to see a specialist.', source)
        office_codes = ({'99212', '99213', '99214', '99215'} if product == 'fepbluebasicpshb' else
                        {'99202', '99203', '99204', '99205', '99212', '99213', '99214', '99215'})
        if kind == 'authorization' and office and codes <= office_codes and str(context.get('pos') or '') == '11':
            return rule('Not required', 'The 2026 FEP brochure lists services requiring prior approval; a routine office E/M visit alone is outside those listed categories. Additional services require their own decision.', source)
        if kind == 'authorization':
            return rule('Verification required', 'The 2026 FEP brochure requires prior approval for selected services and drugs. Match each planned code and indication to its rule.', source, check=True)
    if 'aetna' in names and in_network and day >= '2026-10-01' and product in {
            'openaccessmc', 'openaccessmanagedchoice', 'aetnaopenaccessmanagedchoice',
            'aetnaopenaccessmanagedchoicepos'}:
        if kind == 'referral' and family <= {'office_consultation', 'nerve_conduction'}:
            return rule('Not required', 'Aetna Open Access Managed Choice permits in-network specialist care without a PCP referral.', AETNA_OPEN_ACCESS_SOURCE)
    if {'unitedhealthcare', 'uhc'} & names:
        if 'wellmed' in names or any('wellmed' in _key(plan) for plan in plans):
            return None
        if kind == 'referral':
            if product in {'regionalmedicareadvantageppo', 'localmedicareadvantageppo'}:
                return rule('Not required', 'UnitedHealthcare Texas Medicare Advantage PPO permits specialist care without a referral. Confirm the exact member product.', UHC_TX_MA_REFERRAL_SOURCE)
            if in_network and product in {'nexusacooa', 'nexusacooap'}:
                return rule('Not required', 'NexusACO OA/OAP permits access to network specialists without a PCP referral.', UHC_2026_GUIDE)
            if in_network and product in {'navigate', 'nexusacor'}:
                return rule('Required', 'The PCP must submit an electronic referral before this member sees another network specialist. Check whether the provider is in the PCP group and confirm the referral on file.', UHC_2026_GUIDE, check=True)
            if in_network and product in {'navigatebalanced', 'navigateplus', 'nexusacorb', 'nexusacorp'}:
                return rule('Verification required', 'A PCP referral is needed for the highest specialist benefit tier; the published plan permits a reduced-benefit route without one. Confirm the member tier and PCP group.', UHC_2026_GUIDE, check=True)
        if kind == 'authorization' and day >= '2026-10-01':
            if product in {'regionalmedicareadvantageppo', 'localmedicareadvantageppo',
                           'groupmedicareadvantageppo'} and 'J0585' in codes and in_network:
                return rule('Required', 'The October 2026 Medicare Advantage list requires prior authorization for J0585 Botox. The injection procedure is a separate code; verify the member and any delegated group protocol. Obtain the approval number before treatment.', UHC_MA_2026_AUTH_SOURCE, check=True)
            if '99205' in codes and office and context.get('indication') == 'transplant_evaluation' and not any(product_kind(plan) for plan in plans):
                return rule('Required', 'CPT 99205 requires authorization here only when it is a transplant evaluation. Verify the member and obtain the approval.', UHC_COMMERCIAL_2026_PA, check=True)
            if '99205' in codes and office:
                source = UHC_MA_2026_AUTH_SOURCE if any(product_kind(plan) for plan in plans) else UHC_COMMERCIAL_2026_PA
                return rule('Verification required', 'The published 99205 entry is limited to transplant evaluation; it does not establish PA for a routine neurology consultation. Check the member and indication.', source, check=True)
            if product in {'choiceplus', 'poschoiceplus'} and codes & {'J0585', '64612', '64615'}:
                return rule('Verification required', 'The commercial list does not settle authorization for this Botox drug or injection code. Check the member-specific drug and procedure requirements separately.', UHC_COMMERCIAL_2026_PA, check=True)
            if product in {'regionalmedicareadvantageppo', 'localmedicareadvantageppo'} and codes & {'64612', '64615'}:
                return rule('Verification required', 'The Medicare Advantage list does not establish a procedure-code authorization answer here. Check the member and any delegated rules.', UHC_MA_2026_AUTH_SOURCE, check=True)
            source = UHC_MA_2026_AUTH_SOURCE if any(product_kind(plan) for plan in plans) else UHC_COMMERCIAL_2026_PA
            return rule('Verification required', 'The published code list does not establish authorization for this selected service and member. Check the exact product, code and any delegated rule.', source, check=True)
    if (benefits.get('original_medicare') is True or
            {'traditionalmedicare', 'originalmedicare', 'medicare'} & names
            and product in {'originalmedicare', 'traditionalmedicare'}):
        if kind == 'referral':
            return rule('Not required', 'Original Medicare generally permits specialist visits without a PCP referral.', MEDICARE_REFERRAL_SOURCE)
        if kind == 'authorization' and office and codes <= {'99202', '99203', '99204', '99205',
                                                              '99212', '99213', '99214', '99215'} and str(context.get('pos') or '') == '11':
            return rule('Not required', 'Routine physician-office E/M visits do not need Original Medicare prior authorization. Additional services require separate review.', MEDICARE_REFERRAL_SOURCE)
        if (kind == 'authorization' and str(context.get('pos') or '') in {'19', '22'}
                and codes & {'J0585', '64612', '64615'}):
            return rule('Required', 'CMS requires prior authorization for this listed botulinum toxin code in a hospital outpatient department. Verify the member, service and approval; this rule does not apply to a physician office.', MEDICARE_OPD_PA_SOURCE, check=True)
        if kind == 'authorization' and codes & (cpt_rules.NCS_CODES | cpt_rules.EMG_ADD_ONS):
            return rule('Verification required', 'The CMS EMG/NCS LCD addresses medical necessity and frequency; it does not itself require prior authorization. Check for an applicable PA program.', MEDICARE_EMG_LCD_SOURCE, check=True)
        if kind == 'authorization':
            return rule('Verification required', 'The CMS hospital outpatient PA list does not establish a requirement for this selected service in this setting. Check any other applicable Medicare program.', MEDICARE_OPD_PA_SOURCE, check=True)
    if kind == 'authorization' and 'cigna' in names and in_network and day >= '2026-07-01':
        if product in {'cignappo', 'openaccessplus', 'cignaopenaccessplus', 'cignahmo'} and codes & {'J0585', '64612', '64615'}:
            return rule('Required', 'Cigna lists this selected drug or chemodenervation code separately for precertification. Confirm this member’s applicable care management rules and obtain approval.', CIGNA_2026_PA_SOURCE, check=True)
        if cigna_oap and codes <= (cpt_rules.NCS_CODES | cpt_rules.EMG_ADD_ONS | cpt_rules.SERVICE_FAMILIES['office_consultation']['codes']):
            return rule('Not required', 'These selected office and EMG/NCS CPTs are absent from Cigna’s 2026 Master Precertification List for Open Access Plus.', CIGNA_OAP_DIAGNOSTIC_PA_SOURCE)
        return rule('Verification required', 'The Cigna list does not establish authorization for this selected service under the member’s exact plan. Check the member-specific precertification tool.', CIGNA_2026_PA_SOURCE, check=True)
    if (kind == 'authorization' and 'bluecard' not in product
            and names & BCBSTX_PAYER_NAMES):
        if codes & {'J0585', '64612', '64615'}:
            return rule('Verification required', 'BCBSTX lists J0585 for some 2026 products, but the list has product and ASO exceptions and does not establish authorization for this member or the separate injection code.', BCBSTX_2026_PA_SOURCE, check=True)
        return rule('Verification required', 'The BCBSTX published list does not establish authorization for this member and selected code; product and ASO exceptions require a member-specific check.', BCBSTX_2026_PA_SOURCE, check=True)
    if kind != 'referral' or not in_network:
        return None
    if 'cigna' in names:
        if product == 'cignappo' or cigna_oap:
            return rule('Not required', 'Cigna PPO/Open Access Plus permits in-network specialist visits without a PCP referral.', CIGNA_REFERRAL_SOURCE)
        if product == 'cignahmo':
            return rule('Required', 'Cigna HMO requires a PCP specialist referral for this neurology office visit; verify the member and referral record.', CIGNA_REFERRAL_SOURCE, check=True)
    if names & BCBSTX_PAYER_NAMES and day >= '2026-07-01':
        if product in {'bluechoiceppo', 'bluechoiceppobasic'}:
            return rule('Not required', 'BCBSTX Blue Choice PPO does not require an in-network specialist referral; confirm the member uses this network.', BCBSTX_2026_REFERRAL_SOURCE)
        if product in {'blueessentials', 'blueadvantagehmo'}:
            return rule('Required', 'This BCBSTX HMO product requires a PCP specialist referral; verify the member and referral record.', BCBSTX_2026_REFERRAL_SOURCE, check=True)
    return None

def _uhc_ma_ppo_referral(result: dict, context: dict, plans: list[str]) -> dict | None:
    """The 2026 guide clears referrals for Group MA PPO, not every MA PPO."""
    if not {'unitedhealthcare', 'uhc'} & (context.get('payer_names') or set()):
        return None
    specific = [plan for plan in plans if not generic_plan_label(plan)]
    if not specific or any(_key(plan) not in {
            'unitedhealthcaregroupmedicareadvantageppo',
            'uhcgroupmedicareadvantageppo'} for plan in specific):
        return None
    if not '2026-01-01' <= str(context.get('service_date') or '') <= '2026-12-31':
        return None
    benefits = result.get('benefits') or {}
    identity = result.get('identity') or benefits.get('identity') or {}
    if (benefits.get('active') is not True or benefits.get('service_date_matches') is not True
            or not payer_identity_verified(identity) or not result.get('benefit_source')
            or not context.get('member_id') or not result.get('codes')
            or (result.get('recovery') or {}).get('reason_code') == 'multiple_active_policies'):
        return None
    return {'status': 'Not required',
            'reason': 'The 2026 UnitedHealthcare Group Medicare Advantage PPO policy does not require referrals.',
            'sources': [{**UHC_MA_PPO_REFERRAL_SOURCE, 'source_type': 'official_published_rule'}],
            'applicable_scope': {'payer_product': specific[0], 'codes': sorted(row['code'] for row in result['codes']),
                                 'units_by_code': {row['code']: row.get('units') for row in result['codes']},
                                 'diagnoses': context.get('diagnoses'),
                                 'rendering_npi': context.get('rendering_npi'),
                                 'billing_npi': context.get('billing_npi'), 'tin': context.get('tin'),
                                 'location_id': context.get('location_id'),
                                 'network_tier': benefits.get('network_status'), 'place_of_service': context.get('pos'),
                                 'service_date': context.get('service_date')}}
