"""NMCT's Stedi cost-share precedence for booked visits."""
import re

from app.insurance.provider_specialty import office_role


def copay_type(terms: dict, benefits: dict) -> str | None:
    """Use the selected payer row, never an unrelated copay from the same response."""
    if not terms.get('copay_id') or terms.get('published_plan_rule'):
        return None
    rows = [row for row in terms.get('reported_options') or benefits.get('reported_options') or []
            if row.get('id') == terms['copay_id'] and row.get('kind') == 'copay'
            and row.get('amount_cents') == terms.get('copay_cents')]
    if len(rows) != 1:
        return None
    return copay_row_type(rows[0])


def copay_row_type(row: dict) -> str:
    note = str(row.get('payer_note') or '')
    if re.search(r'\b(?:telemedicine|telehealth|virtual)\b', note, re.I):
        return 'Telehealth'
    if re.search(r'\bspecialist\b', note, re.I):
        return 'Specialist office visit'
    if re.search(r'\b(?:primary care|pcp)\b', note, re.I):
        return 'Primary care office visit'
    if row.get('service_type_code') in {'98', 'BY'}:
        return 'Office visit'
    if re.search(r'\b(?:diagnostic|EMG|NCS)\b', note, re.I):
        return 'Diagnostic'
    return {'1': 'Medical care', '30': 'Health plan', '47': 'Hospital',
            '50': 'Outpatient hospital', '86': 'Emergency', 'UC': 'Urgent care'}.get(
                row.get('service_type_code'), 'Procedure' if row.get('procedure_code') else 'Medical')


def label_selected_copay(result: dict, guidance: dict, lines: list[dict]) -> None:
    if (result.get('prebooking') or guidance.get('amount_cents') is None
            or guidance.get('basis') not in {'office_copay', 'cigna_refundable_office_copay', 'diagnostic_day_copay'}
            or guidance.get('copay_type')):
        return
    benefits = result.get('benefits') or {}
    labels = set()
    for line in lines:
        terms = line.get('benefits') or {}
        if not terms.get('copay_cents'):
            continue
        label = copay_type(terms, benefits)
        if not label:
            return
        labels.add(label)
    if len(labels) == 1:
        guidance['copay_type'] = labels.pop()


def apply_cost_share(line: dict, rules: dict) -> None:
    terms = line['benefits']
    remaining = terms.get('oop_remaining_cents')
    if (terms.get('separate_copay_limit') or type(remaining) is not int or remaining <= 0
            or terms.get('oop_balance_scope') == 'family_fallback'
            or terms.get('network_status') == 'out_of_network'):
        return
    copay = terms.get('copay_cents')
    if copay in (None, 0) and terms.get('coinsurance_percent') is not None:
        rules['cost_share'] = 'coinsurance'
    elif type(copay) is int and copay > 0:
        label = copay_type(terms, {})
        if label:
            line['nmct_copay_type'] = label
            rules['cost_share'] = 'copay'
            line['issues'] = [issue for issue in line['issues']
                              if issue != 'Confirm the remaining individual deductible that applies to this visit.'
                              and not issue.startswith('The insurer returned different coinsurance rows')]


def visit_copay(result: dict, price: dict, benefits: dict, guidance: dict) -> int | None:
    """Collect the single visit copay even when other services have a calculated share."""
    if price.get('copay_application') != 'nmct_visit' or price.get('mode') != 'services':
        return None
    lines = price.get('lines') or []
    copays = [line for line in lines if line.get('nmct_copay_type')]
    if not copays or benefits.get('reported_options') == [] or any(line.get('conditions') or line.get('benefits', {}).get('active') is not True
                         for line in lines):
        return None
    visit = result.get('appointment_context') or {}
    pos = visit.get('place_of_service')
    role = office_role((visit.get('rendering_provider') or {}).get('roles') or [])
    for line in copays:
        terms = line['benefits']
        label = line['nmct_copay_type']
        if (copay_type(terms, benefits) != label or not terms.get('oop_remaining_cents')
                or label == 'Specialist office visit' and role == 'primary_care'
                or label == 'Primary care office visit' and role == 'specialist'
                or label.endswith('office visit') and pos in {'02', '10'}
                or label == 'Telehealth' and pos == '11'):
            return None
        if any(row.get('id') == terms.get('copay_id') and row.get('places_of_service')
               and pos and pos not in row['places_of_service'] for row in terms.get('reported_options') or []):
            return None
    if any(not issue.startswith(('Verify the active clinic contract rate', 'Verify the Aetna plan category',
                                 'Verify the payer plan category', 'Verify the active payer fee'))
           for line in copays for issue in line.get('issues') or []):
        return None
    amounts = {line['benefits']['copay_cents'] for line in copays}
    if len(amounts) != 1:
        return None
    caps = [line['benefits']['oop_remaining_cents'] for line in copays]
    if type(benefits.get('oop_remaining_cents')) is int:
        caps.append(benefits['oop_remaining_cents'])
    if min(caps) <= 0:
        return None
    if all(type(line.get('allowed_cents')) is int for line in copays):
        allowance = sum(line['allowed_cents'] for line in copays)
        if any((line.get('calculation') and line['calculation'].get('allowed_cents') != line['allowed_cents'])
               or (line.get('rate_resolution') or {}).get('status') == 'RATE_UNAVAILABLE'
               for line in copays):
            return None
        caps.append(allowance)
    label = ' / '.join(dict.fromkeys(line['nmct_copay_type'] for line in copays))
    amount = min(amounts.pop(), *caps)
    guidance.update(status='estimated', basis='office_copay' if 'office visit' in label.lower()
                    else 'diagnostic_day_copay', copay_type=label,
                    collection_rule={'mode': 'nmct_stedi_visit_copay', 'reference': 'NMCT Stedi visit copay policy'},
                    reason=f'Collect the Stedi {label.lower()} copay once, subject to the remaining out-of-pocket balance and verified payments. Other cost sharing follows the processed claim.')
    return amount
