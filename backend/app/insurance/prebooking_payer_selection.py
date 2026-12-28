"""Resolve an unsaved card administrator through Stedi without submitting PHI."""

import asyncio
import re

from app.insurance import stedi_payers


async def resolve(payer_id: str, insurer_text: str, support: str | None,
                  api_key: str) -> dict | None:
    text = insurer_text.strip()
    payer = (await stedi_payers.search_payer("", [payer_id], api_key)
             if payer_id else await stedi_payers.search_payer(text, [], api_key)
             if text else None)
    if not payer and payer_id and support == "NOT_SUPPORTED":
        payer = await stedi_payers.unsupported_payer(payer_id, api_key)
    if not payer and not payer_id and text:
        candidates = await stedi_payers.payer_suggestions(text, api_key)
        exact = [row for row in candidates if row["name"].casefold() == text.casefold()]
        if len(exact) == 1 and exact[0].get("eligibility_support") == "NOT_SUPPORTED":
            payer = await stedi_payers.unsupported_payer(exact[0]["id"], api_key)
    return payer


async def reconcile_patient_route(practice_id: str, details: dict, payer: dict | None, api_key: str,
                                  service_date: str | None = None, *, allowed_npis: set[str] | None = None,
                                  rendering_npi: str | None = None, billing_npi: str | None = None) -> tuple[dict, dict | None]:
    """Use separately bound previous policy evidence before the first paid request."""
    from app.insurance import prebooking_patient_route, prebooking_requirements

    member = details.get('member_id') or ''
    if not member or not details.get('birth_date'):
        return details, payer
    mbi = prebooking_requirements.mbi_format(member)
    recovered = await prebooking_patient_route.retained(practice_id, details, payer, api_key)
    medicare = stedi_payers.original_medicare_route(payer)
    needs_names = not all(details.get(key) for key in ('given_name', 'family_name'))
    if recovered and (not payer or not prebooking_requirements.same_route(payer, recovered[1]) or medicare and needs_names):
        return recovered
    # Literal prefixes are advisory; the exact-history search works for every
    # member format, including numeric identifiers and MBIs.
    name = str((payer or {}).get('displayName') or '').casefold()
    mismatch = (('blue' in name and re.fullmatch(r'W[0-9]{9}', member, re.I))
                or ('aetna' in name and re.fullmatch(r'[A-Z]{3}[0-9A-Z]{5,16}', member, re.I))
                or mbi and not medicare or medicare and not mbi)
    unsupported = not payer or (payer.get('transactionSupport') or {}).get('eligibilityCheck') == 'NOT_SUPPORTED'
    if allowed_npis and (mismatch or unsupported or medicare and needs_names or recovered and needs_names):
        try:
            candidate = await asyncio.wait_for(prebooking_patient_route.recent_receipts(
                details, payer or {}, api_key, allowed_npis,
                allow_pattern=bool(not mbi and prebooking_patient_route.member_pattern(member) and (mismatch or unsupported)),
                npi=rendering_npi, billing_npi=billing_npi, day=service_date,
                selected_only=bool(recovered and not (mismatch or unsupported or medicare))), 42)
        except TimeoutError:
            candidate = None
        if candidate and (candidate[0].get('_prebooking_prior_general_reply') or not payer
                          or medicare and needs_names
                          or not prebooking_requirements.same_route(payer, candidate[1])):
            return candidate
    # A carrier name supplied without a directory selection can refer to an
    # administrator with a different route. Use only exact current-date,
    # provider- and patient-bound active receipts to correct that ambiguity.
    if (payer and not recovered and not (mismatch or unsupported or medicare)
            and not details.get('payer_id') and details.get('insurer_text') and service_date and allowed_npis):
        try:
            candidate = await asyncio.wait_for(prebooking_patient_route.recent_receipts(
                details, payer, api_key, allowed_npis, npi=rendering_npi, billing_npi=billing_npi,
                day=service_date, route_day_only=True), 12)
        except TimeoutError:
            candidate = None
        if candidate and candidate[0].get('_prebooking_route_recovery_outcome') == 'exact_date_bound_route':
            return candidate
    # A selected, valid CMS route already has a dedicated identity-recovery
    # path downstream. Chart lookup here is for unresolved routing only.
    if (unsupported or mismatch) and service_date:
        chart = await prebooking_patient_route.chart_route(practice_id, details, payer, api_key, service_date)
        if chart:
            return chart
    return details, payer


def receipt_scopes(lines: list[dict], context: dict | None, *, provisional: bool) -> dict:
    return {'_prebooking_hets_visit_scope': hets_visit_scope(lines, context, provisional=provisional),
            '_prebooking_office_visit_scope': office_visit_scope(lines, context, provisional=provisional)}


def office_visit_scope(lines: list[dict], context: dict | None, *, provisional: bool) -> dict | None:
    """A booked office STC is evidence for this encounter only."""
    from app.insurance import visit_estimate

    if (provisional or len(lines) != 1 or (context or {}).get('status') != 'verified'
            or context.get('place_of_service') != '11'):
        return None
    line = lines[0]
    if (not line.get('confirmed') or line.get('units') != 1 or line.get('modifiers')
            or visit_estimate.clinical_group(line['code']) != 'visit'
            or visit_estimate.service_type(line['code'], {}) != '98'):
        return None
    return {'pos': '11', 'service_types': ['30', '98'], 'office_only': True}


def hets_visit_scope(lines: list[dict], context: dict | None, *, provisional: bool) -> dict | None:
    """Build the booked HETS category set from confirmed services and verified POS."""
    from app.insurance import visit_estimate

    pos = (context or {}).get('place_of_service')
    if (not lines or provisional or (context or {}).get('status') != 'verified'
            or pos not in {'11', '02', '10'} or not all(line.get('confirmed') for line in lines)):
        return None
    categories = {visit_estimate.service_type(line['code'], {}) for line in lines}
    if None in categories:
        return None
    return {'service_types': sorted(categories | {'30'}), 'pos': pos}
