"""Apply a current NMCT Clinical Library insurer contract to network evidence."""
from app.insurance import network_participation


def apply_nmct_library_contract(result: dict, benefits: dict, document: dict | None) -> bool:
    if not document or network_participation.participation_conflict(benefits):
        return False
    if (benefits.get('network_source') == 'payer_participation_message'
            and benefits.get('network_status') == 'in_network'):
        return False
    if (benefits.get('network_status') == 'in_network'
            and benefits.get('network_source') in {'clinic_library_contract', 'clinic_group_agreement'}
            and (result.get('network_evidence') or {}).get('document_id')):
        return False
    payer_disagrees = (benefits.get('network_source') == 'payer_participation_message'
                      and benefits.get('network_status') == 'out_of_network')
    benefits.update(network_status='in_network', network_source='clinic_library_contract',
                    network_evidence_ids=[document['id']], network_provider_npi=None)
    if payer_disagrees:
        benefits['network_conflict'] = True
    result['network_evidence'] = {'decision': 'conflicting_network_evidence' if payer_disagrees else 'confirmed_participating',
        'source': 'clinic_library_contract', 'document_id': document['id'],
        'document_label': document.get('label'),
        'reason': ('The payer reports this provider out of network despite NMCT’s current insurer contract; reconcile before collecting.'
                   if payer_disagrees else
                   'NMCT has a current Clinical Library contract for this insurer; its Medicare, HMO and PPO products are in network.')}
    return True


def apply_inventory_tier(result: dict, benefits: dict, inventory: dict, exclusion: dict) -> None:
    """Use a certified clinic inventory as an operational, never payer-confirmed, tier."""
    if benefits.get('network_conflict'):
        return
    if benefits.get('network_status') == 'in_network' and benefits.get('network_source') in {'payer_participation_message', 'clinic_product_roster'}:
        benefits['network_conflict'] = True
        benefits['network_status'] = 'unknown'
        result['network_evidence'] = {**inventory, 'decision': 'conflicting_network_evidence',
            'reason': 'NMCT’s current product roster or a payer statement conflicts with its certified UHC agreement inventory. Verify the exact product before quoting an in-network amount.'}
        return
    benefits['network_status'] = 'out_of_network'
    benefits['network_source'] = 'clinic_contract_inventory'
    benefits['network_evidence_ids'] = [exclusion['document_id']]
    result['network_evidence'] = {**inventory, 'agreement_exclusion': exclusion,
        'document_id': exclusion['document_id'], 'page': exclusion.get('page'),
        'locator': exclusion.get('locator'),
        'reason': 'NMCT’s certified complete agreement inventory excludes this Regional or Local Medicare Advantage PPO product; out-of-network benefits are used for estimation, without claiming payer confirmation.'}
