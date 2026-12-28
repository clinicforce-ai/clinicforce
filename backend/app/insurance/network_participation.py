"""Provider tier follows scoped contract or payer evidence."""

import re


NMCT_PRACTICE_ID = 'primary'
NMCT_REGISTERED_PRACTICE_ID = 'f378bc13-af1d-4ea5-bfbd-8cd102e42ddc'


def is_nmct_practice(practice_id: str) -> bool:
    return practice_id in {NMCT_PRACTICE_ID, NMCT_REGISTERED_PRACTICE_ID}


def nmct_library_contract(documents: list[dict], payer: str, service_date: str) -> dict | None:
    """A current Library insurer contract covers NMCT's HMO, PPO and Medicare products."""
    def payer_key(value: str) -> str:
        name = str(value or '').casefold()
        matches = []
        if re.search(r'\b(?:bcbs\s*(?:of\s*)?(?:tx|texas)|blue\s+cross(?:\s+and)?\s+blue\s+shield\s+(?:of\s+)?(?:tx|texas))\b', name):
            matches.append('bcbstx')
        if re.search(r'\bunited\s*health(?:care)?\b|\buhc\b', name):
            matches.append('unitedhealthcare')
        for brand in ('wellpoint', 'healthsmart', 'cigna', 'humana', 'multiplan', 'aetna', 'wellcare'):
            if re.search(r'\b' + brand + r'\b', name):
                matches.append(brand)
        return matches[0] if len(matches) == 1 else '' if matches else re.sub(r'[^a-z0-9]', '', name)

    key = payer_key(payer)
    if not key or not service_date:
        return None
    for row in documents:
        if (row.get('kind') != 'contract' or not row.get('id')
                or row.get('effective_from') and row['effective_from'] > service_date
                or row.get('effective_to') and row['effective_to'] < service_date):
            continue
        document_payer = str(row.get('payer') or '').strip()
        if not document_payer:
            label = str(row.get('label') or '').strip()
            if re.fullmatch(r'Cigna\s+contract', label, re.I):
                document_payer = 'Cigna'
            elif re.fullmatch(r'United\s*Health(?:care)?\s+contract', label, re.I):
                document_payer = 'UnitedHealthcare'
        if document_payer and payer_key(document_payer) == key:
            return row
    return None


FEP_BLUE_CHOICE_SOURCE = (
    'https://www.bcbstx.com/docs/provider/tx/standards/manuals/ppo-provider-manual/ppo-sech-fep.pdf'
)


def product_network_relationship(payer: str, product: str, reported_networks: list[str],
                                 contract_network: str, service_date: str) -> dict | None:
    """Identify a product's network without inferring any clinician's participation."""
    normalized = lambda value: re.sub(r'[^a-z0-9]', '', str(value).casefold())
    network = normalized(contract_network)
    reported = {normalized(name) for name in reported_networks if name}
    if network and reported == {network}:
        return {'source': 'patient_bound_payer_network', 'network_name': contract_network}
    if (network == 'bluechoiceppo' and normalized(product) in {'fepbluebasicpshb', 'fepbluestandardfehb'}
            and re.search(r'blue\s+cross.*blue\s+shield.*(?:texas|\btx\b)|bcbs\s*(?:of\s*)?(?:texas|tx)\b|bcbstx', payer, re.I)
            and '2026-01-01' <= service_date <= '2026-12-31' and not reported):
        return {'source': 'official_payer_provider_manual', 'reference': FEP_BLUE_CHOICE_SOURCE,
                'network_name': contract_network, 'effective_from': '2026-01-01',
                'effective_to': '2026-12-31'}
    return None


def participation_conflict(benefits: dict) -> bool:
    return (benefits.get('network_conflict') is True
            or any('provider-network evidence reports nonparticipation' in str(reason).lower()
                   for reason in benefits.get('review_reasons') or []))


def verified_in_network(benefits: dict) -> bool:
    return (benefits.get('network_status') == 'in_network'
            and benefits.get('network_source') in {'clinic_library_contract', 'clinic_group_agreement',
                                                   'payer_participation_message', 'clinic_attested_phcs_roster',
                                                   'clinic_attested_cigna_tpa', 'clinic_attested_cigna_ppo',
                                                   'clinic_attested_aetna_office', 'clinic_product_roster'}
            and not participation_conflict(benefits))


def verified_out_of_network(benefits: dict) -> bool:
    return (benefits.get('network_status') == 'out_of_network'
            and benefits.get('network_source') in {'payer_participation_message', 'clinic_nonparticipation_rule',
                                                  'clinic_contract_inventory', 'clinic_no_blue_contract',
                                                  'clinic_no_insurer_contract'}
            and not participation_conflict(benefits))


def outcome(benefits: dict, evidence: dict) -> str:
    """Keep group contract support distinct from a priced provider network tier."""
    if participation_conflict(benefits):
        return 'UNRESOLVED'
    if evidence.get('decision') == 'in_network_contract_supported':
        return 'IN_NETWORK_CONTRACT_SUPPORTED'
    if verified_in_network(benefits):
        return 'IN_NETWORK_VERIFIED'
    if verified_out_of_network(benefits):
        return ('OUT_OF_NETWORK_CONTRACT_SUPPORTED'
                if benefits.get('network_source') == 'clinic_contract_inventory'
                else 'OUT_OF_NETWORK_VERIFIED')
    return 'UNRESOLVED'


def payer_wide_scope_bound(payload: dict, payer: dict, context: dict | None, benefits: dict,
                           comparison: dict, service_date: str) -> bool:
    """Allow a clinic insurer-wide contract decision without guessing a product rate."""
    from app.insurance import identity, network_product_roster, prebooking, prebooking_271, prebooking_plan_identity, prebooking_requirements
    from app.insurance.stedi_benefits.fields import _stedi_entries

    provider = (context or {}).get("rendering_npi")
    product = benefits.get("plan_details") or {}
    networks = product.get("network_names") or []
    if (not provider or (payload.get("provider") or {}).get("npi") != provider
            or not prebooking_271.raw_provider_npis(payload) <= {provider}
            or not prebooking_requirements.same_payer(payload, payer)
            or not identity.patient_plan_applies(benefits, comparison, service_date)
            or not prebooking_plan_identity.single_active_medical_scope(payload, service_date)
            or benefits.get("source_errors") or participation_conflict(benefits)
            or len(networks) != 1 or product.get("verification_payer")):
        return False
    # A named leased or administered network can have its own clinic contract.
    # Only an explicitly typed medical network without alternate payer cues
    # qualifies for the existing insurer-wide clinic inventory rule.
    network = str(networks[0]).strip()
    plan_type = prebooking.plan_type(payload)
    network_key = network_product_roster.payer_key(network)
    payer_key = network_product_roster.payer_key(payer.get("displayName") or "")
    if (not plan_type or not re.search(rf"\b{plan_type}\b", network, re.I)
            or network_key and network_key != payer_key
            or re.search(r"\b(?:choice\s*plus|bluecard|leased|administrator|multiplan|phcs)\b", network, re.I)):
        return False
    return not any(entity.get("type") in {"PARTY_PERFORMING_VERIFICATION", "PAYER", "OTHER_PAYER"}
                   and not prebooking_requirements.route_contains(payer, entity.get("payerId"))
                   for row in _stedi_entries(payload) for entity in row.get("relatedEntities") or [] if isinstance(entity, dict))
