"""Exact clinic-rate advance eligibility."""

from app.insurance.network_participation import verified_in_network


def common_aetna_office_copay(result: dict, benefits: dict, price: dict,
                              lines: list[dict], basis: str, policy_approved: bool) -> bool:
    """A sourced specialist copay is payable once across unselected office levels."""
    plan = ((result.get('plan_details') or {}).get('stedi') or {}).get('names') or []
    if (policy_approved or result.get('nmct_fixed_office_copay_advance_enabled') is not True
            or str(result.get('payer') or '').strip().casefold() != 'aetna'
            or plan != ['Aetna Choice POS II'] or basis != 'office_copay'
            or benefits.get('active') is not True
            or benefits.get('service_date_matches') is not True
            or benefits.get('has_secondary') or benefits.get('network_conflict')
            or (result.get('card_check') or {}).get('conflicts')
            or not verified_in_network(benefits) or price.get('mode') != 'alternatives'
            or price.get('complete') is not True or price.get('conditional')
            or price.get('service_issues') or result.get('selected_ids')
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or not lines or len(lines) > 4):
        return False
    copays = set()
    source_ids = set()
    for line in lines:
        terms = line.get('benefits') or {}
        copay = terms.get('copay_cents')
        source = [row for row in terms.get('reported_options') or []
                  if row.get('id') == terms.get('copay_id') and row.get('kind') == 'copay']
        if (line.get('code') not in {'99202', '99203', '99204', '99205'}
                or line.get('units') != 1 or line.get('modifiers') or line.get('issues')
                or line.get('conditions') or line.get('allowed_basis') != 'aetna_fee_schedule'
                or (line.get('rate_resolution') or {}).get('status') != 'RESOLVED'
                or type(line.get('allowed_cents')) is not int
                or type(copay) is not int or copay <= 0 or line['allowed_cents'] < copay
                or terms.get('active') is not True or not terms.get('copay_id')
                or terms.get('deductible_applies') is not False
                or str(terms.get('coinsurance_percent')) not in {'0', '0.0', '0.00'}
                or type(terms.get('oop_remaining_cents')) is not int
                or terms['oop_remaining_cents'] < copay or len(source) != 1):
            return False
        row = source[0]
        if (row.get('amount_cents') != copay or row.get('service_type_code') != '98'
                or row.get('network') != 'IN_NETWORK'
                or row.get('coverage_level') not in {'EMPLOYEE_ONLY', 'INDIVIDUAL'}
                or row.get('procedure_code') or row.get('diagnosis_scoped')
                or row.get('places_of_service') and '11' not in row['places_of_service']
                or 'specialist visit or evaluation' not in str(row.get('payer_note') or '').casefold()
                or 'telemedicine' in str(row.get('payer_note') or '').casefold()):
            return False
        copays.add(copay)
        source_ids.add(row['id'])
    return (len(copays) == len(source_ids) == 1
            and price.get('patient_min_cents') == price.get('patient_max_cents') == next(iter(copays)))


def stamp_common_aetna_office_copay(guidance: dict, lines: list[dict]) -> None:
    guidance['collection_rule'] = {
        'mode': 'aetna_common_office_copay_advance',
        'reference': 'Current Stedi specialist office benefit and clinic Aetna fees'}
    guidance['payer_reported_office_copay_cents'] = lines[0]['benefits']['copay_cents']
    guidance['reason'] = ('Collect one payer-reported specialist office copay as a refundable advance. '
                          'The same copay applies to each priced new-patient office E/M alternative; '
                          'choose the billed level from the documented service and reconcile the claim.')


def applies(benefits: dict, price: dict, lines: list[dict],
            basis: str, policy_approved: bool, published_copay: bool, *, prebooking: bool = False) -> bool:
    eligible_bases = {"clinic_contract", "payer_fee_schedule", "aetna_fee_schedule", "bcbstx_rate_fallback"}
    if prebooking:
        eligible_bases.add("prior_contract_reference")
    return (not policy_approved and not published_copay and verified_in_network(benefits)
            and basis in {'patient_obligations', 'anticipated_services', 'office_copay'}
            and price.get('complete') is True and not price.get('conditional')
            and price.get('mode') == 'services' and bool(lines)
            and price.get('patient_min_cents') == price.get('patient_max_cents')
            and all(line.get('rate_resolution', {}).get('status') == 'RESOLVED'
                    and line.get('allowed_basis') in eligible_bases
                    and line.get('allowed_cents') is not None for line in lines))


def note_bcbstx_fallback(guidance: dict, assumptions: list[str], lines: list[dict]) -> None:
    if any(line.get('allowed_basis') == 'bcbstx_rate_fallback' for line in lines):
        assumptions.append('A matching BCBSTX clinic fee replaces a missing insurer fee for this provisional estimate; the insurer allowed amount follows the claim.')
        if guidance['amount_cents'] is not None and guidance['amount_cents'] > 0:
            guidance['reason'] += ' The estimate uses a BCBSTX fee for a CPT without an insurer-specific rate.'
    guidance['assumptions'] = list(dict.fromkeys(assumptions))
