"""Apply the supported Cigna refundable office quote rules in order."""

import re

from app.insurance.botox_review import PROCEDURE_CODES
from app.insurance.identity import patient_plan_applies
from app.insurance.network_participation import verified_in_network
from app.insurance.cigna_clinic_quote import apply_collection
from app.insurance.collection.cigna_ppo_deductible_quote import apply as apply_ppo_quote


def requires_estimate(result: dict, basis: str) -> bool:
    """The Cigna cost-estimator requirement concerns deductible/coinsurance advances."""
    fixed = {"ecw_billing_note", "office_copay", "cigna_refundable_office_copay"}
    if result.get("prebooking"):
        fixed.add("diagnostic_day_copay")
    return "cigna" in str(result.get("payer") or "").casefold() and basis not in fixed


def apply(result: dict, guidance: dict, review: dict | None, assumptions: list[str], *, safe: bool) -> None:
    apply_ppo_quote(result, guidance, review, assumptions, safe=safe)
    apply_collection(result, guidance, review, assumptions, safe=safe)


def botox_deferral(result: dict, lines: list[dict]) -> dict | None:
    """Allow no upfront payment for one in-office OAP injection without a sourced copay."""
    benefits = result.get('benefits') or {}
    identity = result.get('identity') or benefits.get('identity')
    names = ((result.get('plan_details') or {}).get('stedi') or {}).get('names') or []
    codes = result.get('codes') or []
    card = result.get('card_check') or {}
    if not (result.get('payment_mode') == 'insurance'
            and result.get('nmct_fixed_office_copay_advance_enabled') is True
            and (result.get('stedi_payer') or {}).get('id') in {'62308', 'HGJLR'}
            and len(names) == 1 and re.sub(r'[^a-z]', '', str(names[0]).casefold()) == 'openaccessplus'
            and result.get('checked_at') and result.get('eligibility_request_state') in {None, 'complete'}
            and (result.get('appointment_context') or {}).get('place_of_service') == '11'
            and (result.get('service_plan') or {}).get('kind') == 'botox'
            and not result.get('separate_em_planned')
            and patient_plan_applies(benefits, identity, result.get('service_date'))
            and verified_in_network(benefits) and not benefits.get('historical_only')
            and not benefits.get('has_secondary')
            and card.get('status') not in {'conflict', 'mismatch', 'multiple_cards'}
            and not card.get('conflicts')
            and len(codes) == len(lines) == 1):
        return None
    code, line = codes[0], lines[0]
    if not (code.get('code') in PROCEDURE_CODES and code.get('code') == line.get('code')
            and code.get('id') == line.get('id') and code.get('units') == line.get('units') == 1):
        return None
    exact = ((result.get('cpt_authorization') or {}).get('financial_terms') or {}).get(code['code']) or {}
    if (line.get('benefits') or {}).get('copay_cents') or exact.get('copay_cents') or exact.get('copay_unresolved'):
        return None
    return {'amount_cents': 0, 'status': 'zero_advance', 'basis': 'claim_after_service',
            'reason': ('Collect $0 at check-in. No applicable injection copay is verified, and Cigna requires its '
                       'Explanation of Estimate before collecting estimated deductible or coinsurance. '
                       'Final patient responsibility follows the processed claim.'),
            'patient_message': 'No payment is requested at check-in. Final patient responsibility follows the processed Cigna claim.',
            'collection_rule': {'mode': 'cigna_cost_estimate_deferral',
                                'reference': 'Cigna Open Access Plus cost-of-care estimate guidance'}}
