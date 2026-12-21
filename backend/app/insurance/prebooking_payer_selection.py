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
                                  rendering_npi: str | None = None) -> tuple[dict, dict | None]:
    """Use separately bound previous policy evidence before the first paid request."""
    from app.insurance import prebooking_patient_route
    if stedi_payers.original_medicare_route(payer or {}):
        return details, payer
    recovered = await prebooking_patient_route.retained(practice_id, details, payer, api_key)
    if recovered and (not payer or not prebooking_patient_route.prebooking_requirements.same_route(payer, recovered[1])):
        return recovered
    # A W-prefixed ID is a documented Aetna convention, while Blue-card
    # identifiers commonly use three alphanumeric prefix characters. Overlap
    # remains possible: only the practice's uniquely verified cohort can
    # suggest a different route. Don't scan entire history for normal formats.
    name = str((payer or {}).get('displayName') or '').casefold()
    member = details.get('member_id') or ''
    mismatch = (('blue' in name and re.fullmatch(r'W[0-9]{9}', member, re.I))
                or ('aetna' in name and re.fullmatch(r'[A-Z]{3}[0-9A-Z]{5,16}', member, re.I)))
    unsupported = not payer or (payer.get('transactionSupport') or {}).get('eligibilityCheck') == 'NOT_SUPPORTED'
    if allowed_npis and (mismatch or unsupported) and prebooking_patient_route.member_pattern(member):
        try:
            candidate = await asyncio.wait_for(prebooking_patient_route.recent_receipts(
                details, payer or {}, api_key, allowed_npis, allow_pattern=True, npi=rendering_npi, day=service_date), 42)
        except TimeoutError:
            candidate = None
        if candidate and (candidate[0].get('_prebooking_prior_general_reply') or not payer
                          or not prebooking_patient_route.prebooking_requirements.same_route(payer, candidate[1])):
            return candidate
    return details, payer
