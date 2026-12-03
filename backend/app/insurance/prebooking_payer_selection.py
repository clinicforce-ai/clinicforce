"""Resolve an unsaved card administrator through Stedi without submitting PHI."""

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
