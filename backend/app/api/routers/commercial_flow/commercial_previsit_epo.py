"""Current clinic scope and saved summary refresh for BCBS Texas EPO office estimates."""

import re

from app.core import staff_store
from app.insurance import network_participation


def current_nmct_scope(practice_id: str, inputs: dict, source: dict, benefits: dict,
                       evidence: dict, payer_name: str) -> bool:
    """Use the current clinic Library link only for the bound in-network visit."""
    if (not re.search(r'\b(?:bcbs\s*(?:of\s*)?(?:tx|texas)|bcbstx|blue\s+cross(?:\s+and)?\s+blue\s+shield\s+(?:of\s+)?(?:tx|texas))\b', payer_name, re.I)
            or source.get('payer_plan_bound') is not True
            or not network_participation.verified_in_network(benefits)
            or not network_participation.is_nmct_practice(practice_id)
            or evidence.get('decision') != 'confirmed_participating'):
        return False
    contract = network_participation.nmct_library_contract(
        staff_store.list_library(practice_id), payer_name, str(inputs.get('service_date') or ''))
    return bool(contract and contract.get('id') == evidence.get('document_id'))


def refresh_saved_summary(benefits: dict, price: dict, issues: list[str]) -> bool:
    """Replace obsolete summary financial conflicts after one complete EPO reprice."""
    lines = price.get('lines') or []
    if (not price.get('complete') or len(lines) != 1
            or (line_terms := lines[0].get('benefits') or {}).get('deductible_default_source')
                != 'bcbstx_epo_no_copay_rule'):
        return False
    for key in ('deductible_remaining_cents', 'deductible_id', 'oop_remaining_cents', 'oop_id',
                'deductible_annual_cents', 'oop_annual_cents', 'oop_remaining_conflict_ids',
                'oop_annual_conflict_ids', 'coinsurance_percent', 'coinsurance_id',
                'copay_cents', 'deductible_applies', 'deductible_applicability'):
        benefits[key] = line_terms.get(key)
    stale_financial = ('conflicting annual individual out-of-pocket',
        'conflicting remaining individual out-of-pocket', 'different coinsurance rows',
        'remaining individual deductible', 'remaining individual out-of-pocket',
        'which copay or coinsurance term')
    benefits['review_reasons'] = [reason for reason in benefits.get('review_reasons') or []
        if not any(label in reason.lower() for label in stale_financial)]
    benefits['requires_review'] = bool(benefits['review_reasons'])
    return all(issue == 'This practice has no single verified provider-network record for this eCW provider and location.'
               for issue in issues)
