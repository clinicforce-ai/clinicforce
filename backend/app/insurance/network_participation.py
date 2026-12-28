"""Provider tier follows scoped contract or payer evidence."""

import re


NMCT_PRACTICE_ID = 'primary'
NMCT_REGISTERED_PRACTICE_ID = 'f378bc13-af1d-4ea5-bfbd-8cd102e42ddc'


def is_nmct_practice(practice_id: str) -> bool:
    return practice_id in {NMCT_PRACTICE_ID, NMCT_REGISTERED_PRACTICE_ID}


def apply_nmct_insurer_policy(result: dict, benefits: dict, practice_id: str, payer: str, *, plan_bound: bool = False) -> bool:
    """NMCT participates across the insurer's networks. This supplies no fee schedule."""
    if not is_nmct_practice(practice_id) or benefits.get('active') is not True:
        return False
    from app.insurance.identity import patient_benefits_bound
    identity = result.get('identity') or benefits.get('identity') or {}
    if not plan_bound and not patient_benefits_bound(identity):
        return False
    coverage = benefits.get('coverage_evidence') or {}
    day = result.get('service_date')
    if (benefits.get('coverage_status_conflict') or benefits.get('coverage_dates_invalid')
            or coverage.get('status') in {'INACTIVE', 'EXPIRED', 'FUTURE', 'CONFLICT'}
            or day and (coverage.get('end') and coverage['end'] < day
                        or coverage.get('start') and coverage['start'] > day)):
        return False
    brands = re.findall(r'\b(?:blue\s*cross|blue\s*shield|bcbs(?:tx)?|aetna|cigna|humana|'
                        r'united\s*health\s*care|uhc)\b', payer, re.I)
    insurers = {'blue' if name.lower().startswith(('blue', 'bcbs')) else name.lower()
                for name in brands}
    if benefits.get('original_medicare') is True:
        insurers = {'original_medicare'}
    if len(insurers) != 1:
        return False
    if participation_conflict(benefits) or benefits.get('network_source') == 'payer_participation_message':
        return True
    if verified_in_network(benefits) and benefits.get('network_source') != 'clinic_nmct_insurer_policy':
        return True
    benefits.update(network_status='in_network', network_source='clinic_nmct_insurer_policy',
                    network_evidence_ids=[], network_provider_npi=None)
    result.pop('agreement_exclusion', None)
    result['network_evidence'] = {
        'decision': 'in_network_by_clinic_attestation', 'source': 'clinic_nmct_insurer_policy',
        'reason': 'NMCT treats all networks for this insurer as in network under clinic policy.',
    }
    return True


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
                                                   'clinic_attested_aetna_office', 'clinic_product_roster',
                                                   'clinic_nmct_insurer_policy'}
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


def collection_source_label(result: dict, benefits: dict, candidate_network: str | None) -> str:
    return ('Signed Texas BlueCard agreement and scoped clinic provider-network record'
            if (result.get('network_evidence') or {}).get('product_network_source') == 'signed_bluecard_agreement' else
            'Clinic Blue contract policy and scoped provider-network record'
            if (result.get('network_evidence') or {}).get('product_network_source') == 'clinic_blue_contract_policy' else
            'Current signed clinic agreement; review member product and clinician tier'
            if (result.get('network_evidence') or {}).get('decision') == 'in_network_contract_supported' else
            'Payer statement about the requesting provider' if verified_in_network(benefits) and benefits.get('network_source') == 'payer_participation_message' else
            'NMCT all-network insurer policy' if benefits.get('network_source') == 'clinic_nmct_insurer_policy' else
            'Current Clinical Library contract' if verified_in_network(benefits) and benefits.get('network_source') == 'clinic_library_contract' else
            'Clinic-stated PHCS/MultiPlan participation; payer-specific provider tier not returned' if benefits.get('network_source') == 'clinic_attested_phcs_roster' else
            'Clinic-stated Aetna Choice POS II office participation for the matched group and provider; payer confirmation not returned' if benefits.get('network_source') == 'clinic_attested_aetna_office' else
            ('Clinic-stated Cigna participation for this Allegiance-administered office visit; provider tier not independently confirmed by the administrator' if benefits.get('network_source') == 'clinic_attested_cigna_tpa' else 'Clinic-stated Cigna PPO participation for the matched office provider; payer confirmation not returned') if benefits.get('network_source') in {'clinic_attested_cigna_tpa', 'clinic_attested_cigna_ppo'} else
            'Legacy NMCT clinic policy; recalculate against current Clinical Library contracts' if benefits.get('network_source') == 'clinic_nmct_policy' else
            'No contract linked to this exact payer product and provider' if benefits.get('network_source') == 'clinic_library_absent' else
            'Payer and clinic provider participation evidence conflict' if participation_conflict(benefits) else
            'In-network label has no current product/provider participation source' if benefits.get('network_status') == 'in_network' else
            'Payer statement about the requesting provider' if verified_out_of_network(benefits) and benefits.get('network_source') == 'payer_participation_message' else
            'Certified clinic agreement inventory; payer participation not independently confirmed' if verified_out_of_network(benefits) and benefits.get('network_source') == 'clinic_contract_inventory' else
            'No current Blue contract registered in the clinic Library' if verified_out_of_network(benefits) and benefits.get('network_source') == 'clinic_no_blue_contract' else
            'No current insurer contract registered in the NMCT Clinical Library' if verified_out_of_network(benefits) and benefits.get('network_source') == 'clinic_no_insurer_contract' else
            'Clinic administrator attestation for this product and provider; payer participation not independently confirmed' if verified_out_of_network(benefits) and (result.get('network_evidence') or {}).get('source') == 'clinic_admin_attestation' else
            'Current scoped clinic nonparticipation rule' if verified_out_of_network(benefits) else
            'The plan returned out-of-network benefit terms without establishing this provider tier' if benefits.get('network_status') == 'out_of_network' else
            f'No exact product and rendering-provider link to the {candidate_network} agreement' if candidate_network else
            f'No exact product and rendering-provider link in the {(result.get("network_evidence") or {}).get("network_name")} agreement' if (result.get('network_evidence') or {}).get('network_name') else
            (result.get('network_evidence') or {}).get('reason') or 'No provider participation result available')
