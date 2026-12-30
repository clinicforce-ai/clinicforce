"""Apply the reported Heritage HDHP family deductible default to a specialist visit."""
from app.insurance.provider_specialty import office_role

FAMILY_DEFAULT_SOURCE = 'bcbstx_heritage_family_deductible'
FAMILY_DEFAULT_NOTE = 'DEDUCTIBLE APPLIES TO ALL BENEFITS UNLESS OTHERWISE INDICATED'
FAMILY_ISSUE = 'Confirm whether the positive family deductible balance applies to this service.'


def apply(terms: dict, rules: dict) -> None:
    """Use the selected family accumulator only when its payer instruction covers the office benefit."""
    if (rules.get('prospective_accumulators') or rules.get('place_of_service') != '11'
            or office_role(rules.get('provider_specialties') or []) != 'specialist'
            or terms.get('deductible_balance_scope') != 'family_fallback'
            or terms.get('deductible_applies') is False or terms.get('deductible_waiver_ids')
            or set(terms.get('deductible_applicability_ids') or []) - {terms.get('family_deductible_id')}
            or terms.get('deductible_annual_cents') is not None
            or terms.get('network_status') != 'in_network' or terms.get('active') is not True
            or terms.get('copay_cents') != 0 or terms.get('source_errors')
            or terms.get('separate_copay_limit') or terms.get('oop_balance_scope')
            or terms.get('has_secondary') or terms.get('coverage_status_conflict')
            or set(terms.get('review_reasons') or []) - {FAMILY_ISSUE,
                "Confirm the plan's referral requirement and, if required, that a referral is on file.",
                'Confirm whether authorization applies to this service and, if required, that it is approved.'}):
        return
    options = {row['id']: row for row in terms.get('reported_options') or [] if row.get('id')}
    deductible, copay, coinsurance, oop, family_oop = (
        options.get(terms.get(key), {}) for key in
        ('deductible_id', 'copay_id', 'coinsurance_id', 'oop_id', 'family_oop_id'))
    rows = (deductible, copay, coinsurance, oop, family_oop)
    if (any(row.get('plan_name') != 'SF HDHP HERITAGE' or row.get('plan_association') != 'medical'
            or row.get('plan_index') is None or row.get('diagnosis_scoped') or row.get('procedure_code')
            for row in rows)
            or len({row['plan_index'] for row in rows}) != 1):
        return
    if (deductible.get('kind') != 'deductible' or deductible.get('coverage_level') != 'FAMILY'
            or deductible.get('service_type_code') != '30' or deductible.get('time_period') != 'REMAINING'
            or deductible.get('network') != 'IN_NETWORK'
            or str(deductible.get('payer_note') or '').strip().rstrip('.').upper() != FAMILY_DEFAULT_NOTE
            or type(deductible.get('amount_cents')) is not int or deductible['amount_cents'] <= 0
            or deductible['amount_cents'] != terms.get('deductible_remaining_cents')
            or deductible['id'] != terms.get('family_deductible_id')):
        return
    if (copay.get('kind') != 'copay' or copay.get('amount_cents') != 0
            or copay.get('network') not in {'IN_NETWORK', 'IN_AND_OUT_OF_NETWORK'}
            or coinsurance.get('kind') != 'coinsurance' or coinsurance.get('network') != 'IN_NETWORK'
            or str(coinsurance.get('percent')) not in {'20', '20.0', '20.00'}
            or terms.get('coinsurance_percent') != coinsurance.get('percent')
            or any(row.get('service_type_code') != '98' or row.get('coverage_level') != 'INDIVIDUAL'
                   or str(row.get('payer_note') or '').strip().upper() != 'BENEFITCLASS-SPECIALIST'
                   or row.get('places_of_service') and '11' not in row['places_of_service']
                   for row in (copay, coinsurance))):
        return
    if (any(row.get('kind') != 'out_of_pocket' or row.get('service_type_code') != '30'
            or row.get('network') != 'IN_NETWORK' or row.get('time_period') != 'REMAINING'
            or type(row.get('amount_cents')) is not int for row in (oop, family_oop))
            or oop.get('coverage_level') != 'INDIVIDUAL' or family_oop.get('coverage_level') != 'FAMILY'
            or oop['amount_cents'] != terms.get('oop_remaining_cents')
            or not 0 < oop['amount_cents'] <= family_oop['amount_cents']):
        return
    terms.update(deductible_applies=True, deductible_applicability='APPLIES',
                 deductible_default_source=FAMILY_DEFAULT_SOURCE,
                 deductible_applicability_ids=[deductible['id']])
    terms['review_reasons'] = [reason for reason in terms.get('review_reasons') or []
                               if reason != FAMILY_ISSUE]
    terms['requires_review'] = bool(terms['review_reasons'])
