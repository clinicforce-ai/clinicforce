"""Refundable primary Part B share for a verified Medicare office visit."""

from decimal import Decimal, InvalidOperation

from app.insurance.collection.requirements import requirement_blocker
from app.insurance.identity import patient_benefits_bound


def _twenty(percent: object) -> bool:
    try:
        value = Decimal(str(percent))
        return value.is_finite() and value == 20
    except (InvalidOperation, TypeError, ValueError):
        return False


def quote(result: dict, review: dict | None = None, *, bound_prospective_payer: bool = False) -> dict | None:
    benefits = result.get('benefits') or {}
    price = result.get('price_range') or {}
    lines = price.get('lines') or []
    line = lines[0] if len(lines) == 1 else {}
    terms = line.get('benefits') or {}
    policies = sorted((row for row in result.get('coverage_records') or []
                       if row.get('status') == 'active'), key=lambda row: row.get('order') or 999999)
    identity = result.get('identity') or benefits.get('identity') or {}
    day = str(result.get('service_date') or '')[:10]
    fee = line.get('unit_allowed_cents')
    if (result.get('payment_mode') != 'insurance' or result.get('plan') != 'MB'
            or not bound_prospective_payer and (not str(result.get('payer') or '').casefold().startswith('medicare')
                or (result.get('stedi_payer') or {}).get('id') not in {'CMS', 'JDNSN', 'TPTWE'})
            or result.get('eligibility_request_state') != 'complete' or result.get('eligibility_failure')
            or benefits.get('original_medicare') is not True or benefits.get('active') is not True
            or benefits.get('service_date_matches') is False or not patient_benefits_bound(identity)
            or benefits.get('has_secondary') is not True or benefits.get('qmb_status') == 'protected'
            or (result.get('billing_protection') or {}).get('status') == 'qmb'
            or benefits.get('source_errors') or benefits.get('coverage_status_conflict')
            or benefits.get('coverage_dates_invalid') or benefits.get('historical_only')
            or benefits.get('network_conflict') or result.get('refresh_requires_selection') is True
            or (result.get('recovery') or {}).get('reason_code') == 'same_policy_evidence_conflict'
            or (result.get('billing_note') or {}).get('kind') in {'no_collection', 'self_pay'}
            or (result.get('card_check') or {}).get('status') in {'conflict', 'mismatch', 'multiple_cards'}
            or (benefits.get('medicare_part_b_secondary') or {}).get('status') == 'reported'
            or (result.get('coordination') or {}).get('status') in {'primacy_reported', 'primacy_conflict'}
            or (result.get('collection_policy') or {}).get('mode') == 'defer_to_claim'
            or requirement_blocker(result) is not None
            or len(policies) != 2 or [row.get('order') for row in policies] != [1, 2]
            or policies[0].get('id') != (result.get('insurance_details') or {}).get('coverage_id')
            or not any('medicare' in str(name).casefold() for name in policies[0].get('payer') or [])
            or not any(('blue cross' in str(name).casefold() or 'bcbs' in str(name).casefold())
                       for name in policies[1].get('payer') or [])
            or (result.get('appointment_context') or {}).get('place_of_service') != '11'
            or len(day) != 10 or price.get('mode') != 'services' or len(lines) != 1
            or price.get('conditional') or price.get('service_issues')
            or result.get('selected_ids') != [line.get('id')]
            or line.get('code') != '99203' or line.get('units') != 1
            or line.get('modifiers') or line.get('conditions')
            or line.get('allowed_basis') != 'medicare_fee_schedule'
            or (line.get('rate_resolution') or {}).get('status') != 'RESOLVED'
            or type(fee) is not int or not 0 < fee <= 100_000_000
            or line.get('allowed_cents') != fee
            or not line.get('rate_effective_from') or str(line['rate_effective_from'])[:10] > day
            or (line.get('rate_effective_to') and str(line['rate_effective_to'])[:10] < day)
            or terms.get('active') is False or terms.get('service_date_matches') is False
            or any(terms.get(key) for key in ('source_errors', 'coverage_status_conflict',
                                             'coverage_dates_invalid', 'network_conflict', 'historical_only'))
            or benefits.get('deductible_remaining_cents') != 0
            or terms.get('deductible_remaining_cents') != 0
            or benefits.get('copay_cents') not in {None, 0} or terms.get('copay_cents') not in {None, 0}
            or not _twenty(benefits.get('coinsurance_percent'))
            or not _twenty(terms.get('coinsurance_percent'))):
        return None
    share = (fee + 2) // 5
    payments = (review or {}).get('payments') or {}
    paid = payments.get('amount_cents') if payments.get('reference') else (
        result.get('arrival_collection') or {}).get('payments_received_cents')
    if paid is not None and (type(paid) is not int or paid < 0):
        return None
    return {'amount_cents': max(0, share - (paid or 0)),
            'primary_medicare_share_cents': share, 'reference_total_cents': share,
            'reference_fee_cents': fee, 'payments_applied_cents': paid or 0}


def _other_payer_conflict(payload: dict, raw: list[list[str]], repeat: str, secondary: dict, day: str) -> bool:
    """Distinguish Part D enrollment from medical MSP in the HETS response."""
    from app.insurance.identity import normalized
    from app.insurance.stedi_benefits.fields import _stedi_entries, coverage_kind
    from app.insurance.stedi_benefits.payer_order import other_payer_applies

    # CMS HETS Companion Guide 2026-4 §§7.18 and 7.20: EB*R**88*OT
    # identifies Part D; medical MSP enrollment describes policies primary to
    # Medicare. A pharmacy-only row cannot conflict with a physician office claim.
    if any(row[:2] == ['EB', 'R'] and (row[4:5] != ['OT'] or len(row) < 5
                                     or set(row[3].split(repeat)) != {'88'}) for row in raw):
        return True
    expected = normalized(secondary.get('insurer_text'))
    for row in _stedi_entries(payload):
        if row.get('code') != 'R' or not other_payer_applies(row, day):
            continue
        if set(row.get('serviceTypeCodes') or []) == {'88'} and coverage_kind(row, payload) == 'supplementary':
            continue
        entities = row.get('relatedEntities') or row.get('benefitsRelatedEntities') or []
        if len(entities) != 1 or not isinstance(entities[0], dict) or not expected:
            return True
        entity = entities[0]
        role = str(entity.get('type') or entity.get('entityIdentifier') or '').upper().replace(' ', '_')
        name = ((entity.get('name') or {}).get('organization') if isinstance(entity.get('name'), dict)
                else entity.get('entityName'))
        if role != 'SECONDARY_PAYER' or normalized(name) != expected:
            return True
    return False


def prospective_quote(details: dict, context: dict, payer: dict, provider: dict, payload: dict,
                      day: str, lines: list[dict], benefits: dict, comparison: dict, price: dict,
                      review: dict, protection: dict | None, collection_policy: dict) -> dict | None:
    """Project the same approved policy from bound, date-scoped prospective evidence."""
    from app.insurance import commercial, identity, prebooking, prebooking_271, prebooking_collection
    from app.insurance import prebooking_recovery, prebooking_requirements, stedi_payers
    from app.insurance.stedi_benefits.fields import _stedi_entries
    from app.insurance.stedi_benefits.qmb import reported

    policy = details.get('_prebooking_ecw_policy') or {}
    others = policy.get('other_policies') or []
    secondary = others[0] if len(others) == 1 else {}
    first_source, second_source = policy.get('source') or {}, secondary.get('source') or {}
    npi = provider.get('npi')
    if (policy.get('service_date') != day or policy.get('active_count') != 2 or policy.get('multiple') is not True
            or len(others) != 1 or not first_source.get('_patient_id')
            or type(policy.get('order')) is not int or policy['order'] != 1
            or type(secondary.get('order')) is not int or secondary['order'] != 2
            or first_source['_patient_id'] != second_source.get('_patient_id')
            or not first_source.get('coverage_id') or not second_source.get('coverage_id')
            or first_source['coverage_id'] == second_source['coverage_id'] or not secondary.get('member_id')
            or not identity.normalized(details.get('member_id'))
            or identity.normalized(policy.get('member_id')) != identity.normalized(details['member_id'])
            or details.get('collection_blocker') or details.get('relationship') == 'dependent'
            or collection_policy.get('mode') in {'defer_to_claim', 'collect_verified_copay'}
            or details.get('payment_preference') == 'self_pay' or not npi
            or npi not in {context.get('billing_npi'), context.get('rendering_npi')}
            or (payload.get('provider') or {}).get('npi') != npi or not prebooking.matches_identity(payload, details)
            or commercial.eligibility_errors(payload) or prebooking_recovery.warning_actions(payload)
            or not stedi_payers.active_part_b_271(payload, day)
            or not (prebooking_requirements.same_payer(payload, payer) and stedi_payers.original_medicare_route(payer)
                    or payer.get('stediId') == payload.get('payerId') == '04412' and stedi_payers.original_medicare_271(payload))
            or payload.get('_prebooking_raw_conflicts') or payload.get('_prebooking_card_financial_conflict')
            or payload.get('_prebooking_additional_financial_conflict')):
        return None

    # Current bound HETS Part B without a QMB enrollment period establishes
    # absence of protection in the same way as the existing HETS clearance.
    raw, _, repeat = prebooking_271._segments(payload.get('x12'))
    raw_identity = prebooking_271.medicare_subscriber_identity(payload, details)
    if (not raw_identity or prebooking_271.raw_provider_npis(payload) != {npi}
            or any(identity.normalized(raw_identity.get(key)) != identity.normalized(details.get(key))
                   for key in ('given_name', 'family_name'))
            or any(row[:1] == ['EB'] and row[4:5] == ['QM'] for row in raw)
            or _other_payer_conflict(payload, raw, repeat, secondary, day)
            or any(reported(row) for row in _stedi_entries(payload))
            or benefits.get('medicare_part_b_secondary')
            or payload.get('_prebooking_medicare_order_reported')
            or (payload.get('_verified_coordination') or {}).get('mode')
            or prebooking_collection.operational_blocker({**benefits, 'has_secondary': False,
                                                          'reported_secondary_payer': None}, price)):
        return None

    records = [{'id': item['source']['coverage_id'], 'status': 'active', 'order': item.get('order'),
                'payer': [item.get('insurer_text')]} for item in (policy, secondary)]
    result = {'payer': payer.get('displayName'), 'stedi_payer': {'id': payer.get('stediId')},
              'plan': 'MB', 'payment_mode': 'insurance', 'service_date': day,
              'eligibility_request_state': 'complete', 'appointment_context': context,
              'identity': comparison, 'benefits': benefits, 'price_range': price,
              'coverage_records': records, 'insurance_details': {'coverage_id': first_source['coverage_id']},
              'selected_ids': [line['id'] for line in lines], 'billing_protection': protection,
              'collection_policy': collection_policy, 'billing_note': review.get('billing_note'),
              'card_check': review.get('card_check'), 'coordination': review.get('coordination')}
    evidence = quote(result, review, bound_prospective_payer=True)
    if evidence is None:
        return None
    return {'amount_cents': evidence['amount_cents'], 'basis': 'medicare_verified_office_advance',
            'reason': ('Collect the refundable 20% Medicare Part B share for provisional CPT 99203, '
                       'less recorded payments. Medicare reports a met deductible and 20% coinsurance; '
                       'the dated clinic Medicare fee supplies the price. Reconcile the Blue Cross claim '
                       'and refund any excess.'), 'components': None}


def apply(result: dict, guidance: dict, review: dict | None = None) -> None:
    if (guidance.get('basis') != 'claim_after_service' or guidance.get('amount_cents') != 0
            or (guidance.get('collection_rule') or {}).get('mode') != 'original_medicare_office_deferral'):
        return
    evidence = quote(result, review)
    if evidence is None:
        return
    guidance.update(evidence, status='estimated', basis='medicare_verified_office_advance',
        reason=('Collect the refundable 20% Medicare Part B share for provisional CPT 99203, '
                'less recorded payments. Medicare reports a met deductible and 20% coinsurance; '
                'the dated clinic Medicare fee supplies the price. Reconcile the Blue Cross claim '
                'and refund any excess.'),
        patient_message=('This is a refundable Medicare Part B advance, not your final bill. '
                         'Any amount paid by Blue Cross or exceeding the final balance is refunded.'),
        collection_rule={'mode': 'original_medicare_verified_office_advance',
                         'reference': 'Visit-date Original Medicare Part B terms and dated clinic Medicare fee'})
    guidance.setdefault('assumptions', []).append(
        'Blue Cross may pay some or all of the Medicare share; final responsibility follows both claims.')
