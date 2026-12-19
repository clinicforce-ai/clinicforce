"""Officially identified public employer plans and their benefit documents."""

from app.insurance import commercial, identity, prebooking_requirements


# These are public plan identifiers, not member records or financial defaults.
# Keep the identification and benefit-document periods together. The benefit
# rules are read and reconciled from the versioned publisher document.
PROGRAMS = {
    "bcbstx_trs_care_standard_2026": {
        "payer_id": "84980", "group": "485000", "prefix": "T3X",
        "start": "2026-01-01", "end": "2026-12-31",
        "name": "TRS Care Standard Plan",
        "url": "https://www.bcbstx.com/trscarestandard/pdf/trs-cs-sbc-2026.pdf",
        "identification_sources": [
            "https://www.bcbstx.com/provider/education/education/trs-tools",
            "https://joinactivecare.trs.texas.gov/files/documents/slide-deck-trs-care-standard-webinar-2026.pdf",
        ],
    },
}


def documents(payload: dict, payer: dict, day: str) -> dict:
    """Offer exact public program documents from locally bound policy identifiers."""
    product = commercial.plan_details(payload)
    member = identity.normalized((payload.get("subscriber") or {}).get("memberId"))
    if not prebooking_requirements.same_payer(payload, payer) or len(product.get("names") or []) > 1:
        return {}
    return {
        f"program_{index}": {"url": plan["url"], "label": plan["name"], "official_program": key}
        for index, (key, plan) in enumerate(PROGRAMS.items())
        if plan["start"] <= day <= plan["end"] and payload.get("payerId") == plan["payer_id"]
        and identity.normalized(product.get("group_number")) == identity.normalized(plan["group"])
        and member.startswith(identity.normalized(plan["prefix"]))
    }


def binding(document: dict, product: dict, day: str, payload: dict | None) -> dict | None:
    """Revalidate an offered public program against its actual document and policy."""
    plan = PROGRAMS.get(document.get("official_program"))
    member = identity.normalized(((payload or {}).get("subscriber") or {}).get("memberId"))
    if (not plan or len(product.get("names") or []) > 1 or (payload or {}).get("payerId") != plan["payer_id"]
            or not member.startswith(identity.normalized(plan["prefix"])) or document.get("url") != plan["url"] or not plan["start"] <= day <= plan["end"]
            or identity.normalized(product.get("group_number")) != identity.normalized(plan["group"])
            or commercial._key(plan["name"]) not in commercial._key(document.get("cover"))):
        return None
    return {"official_program": document["official_program"], "identity_sources": plan["identification_sources"]}
