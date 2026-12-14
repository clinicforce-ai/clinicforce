"""Bind FEP Preferred office terms to the exact patient and clinic provider."""
from app.insurance.identity import patient_plan_applies
from app.insurance.network_participation import verified_in_network


def provider_verified(benefits: dict, source: dict, inputs: dict,
                      rules: dict, evidence: dict | None) -> bool:
    plan = benefits.get('plan_details') or {}
    product = plan.get('identified_product')
    focus = (plan.get('names') == ['FEP BLUE FOCUS']
             and str(plan.get('group_number') or '') in {'131', '132', '133'}
             and patient_plan_applies(benefits, benefits.get('identity'),
                                      str(inputs.get('service_date') or '')))
    npi = rules.get('provider_npi')
    if not verified_in_network(benefits) or not npi:
        return False
    if focus:
        evidence = evidence or {}
        return (benefits.get('network_source') == 'clinic_group_agreement'
                and evidence.get('decision') == 'in_network_contract_supported'
                and evidence.get('network_name') == 'Blue Choice PPO'
                and evidence.get('product_network_source') in {
                    'clinic_blue_contract_policy', 'official_payer_provider_manual'}
                and bool(evidence.get('document_id') and evidence.get('document_sha256'))
                and evidence.get('rendering_npi') == npi
                and evidence.get('billing_npi') == (source.get('billing_provider') or {}).get('npi')
                and evidence.get('location_id') == source.get('location_id')
                and evidence.get('place_of_service') == rules.get('place_of_service') == '11'
                and evidence.get('service_date') == inputs.get('service_date'))
    if (product not in {'FEP Blue Basic PSHB', 'FEP Blue Standard FEHB'}
            or source.get('payer_plan_bound') is not True
            or source.get('payer_plan_names') != [product]):
        return False
    if benefits.get('network_source') == 'payer_participation_message':
        return benefits.get('network_provider_npi') == npi
    evidence = evidence or {}
    return (benefits.get('network_source') == 'clinic_group_agreement'
            and evidence.get('decision') == 'in_network_contract_supported'
            and evidence.get('product_network_source') == 'official_payer_provider_manual'
            and bool(evidence.get('document_id') and evidence.get('document_sha256'))
            and evidence.get('product') == product
            and evidence.get('rendering_npi') == npi
            and evidence.get('billing_npi') == (source.get('billing_provider') or {}).get('npi')
            and evidence.get('location_id') == source.get('location_id')
            and evidence.get('place_of_service') == rules.get('place_of_service')
            and evidence.get('service_date') == inputs.get('service_date'))
