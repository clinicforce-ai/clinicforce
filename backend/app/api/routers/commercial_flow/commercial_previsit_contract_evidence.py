"""Check the clinic contract and product mapping evidence for pricing."""
from __future__ import annotations

from app.api.routers import commercial_estimator as _api


def _network_contract_evidence(practice_id: str, network: dict, profile: dict, service_date: str = '') -> dict:
    evidence = {key: network.get(key) for key in ('network_name', 'evidence_reference', 'effective_from', 'effective_to')}
    def current(document: dict) -> bool:
        return (document.get('kind') == 'contract' and document.get('content_type') == 'application/pdf'
                and (not service_date or not document.get('effective_from') or document['effective_from'] <= service_date)
                and (not service_date or not document.get('effective_to') or document['effective_to'] >= service_date))
    library_source = (profile.get('rules') or {}).get('library_source') or {}
    document_id = library_source.get('document_id')
    if document_id and network.get('evidence_reference') == library_source.get('reference') == f'library:{document_id}':
        document = _api.staff_store.get_library(document_id, practice_id)
        if (document and current(document)
                and (not service_date or not library_source.get('effective_from')
                     or library_source['effective_from'] <= service_date)
                and document.get('sha256') == library_source.get('sha256')):
            evidence.update(document_id=document_id, document_label=document['label'],
                            locator=library_source.get('locator'),
                            origin=library_source.get('origin'))
    if not evidence.get('document_id') and network.get('payer_connection_id'):
        payer = _api.commercial_store.connection(practice_id, network['payer_connection_id'])
        if payer and payer.get('display_name'):
            contracts = [document for document in _api.staff_store.list_library(practice_id)
                         if current(document)
                         and document.get('payer')
                         and _api.insurance_identity.normalized(document['payer']) == _api.insurance_identity.normalized(payer['display_name'])]
            if len(contracts) == 1:
                evidence.update(related_document_id=contracts[0]['id'], related_document_label=contracts[0]['label'])
            elif len(contracts) > 1:
                evidence['reason'] = 'Multiple current payer contracts are in the Clinical Library; none is linked to this plan.'
    return evidence

def _product_mapping_evidence(profile: dict, network: dict, source: dict, service_date: str) -> dict | None:
    """Retain the administrator record used to alias a payer product."""
    payer_names = source.get('payer_plan_names') or []
    if not payer_names and source.get('payer_plan_bound'):
        payer_names = [source.get('plan')]
    product = _api.insurance_identity.normalized(payer_names[0]) if len(payer_names) == 1 else ''
    if (not source.get('payer_plan_bound') or not product
            or product == _api.insurance_identity.normalized(network.get('plan_matcher'))):
        return None
    row = _api._applicable_product_mapping(network, profile, source, service_date)
    if row and product in {_api.insurance_identity.normalized(name) for name in row.get('products') or []}:
        return {key: row.get(key) for key in ('reference', 'actor_id', 'verified_at',
                                              'valid_from', 'valid_to', 'contract_product',
                                              'rate_plan_matcher', 'network_identifiers')}
    return None
