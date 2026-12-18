"""Patient-bound plan discovery for prospective financial recovery."""
from __future__ import annotations

import re

from fastapi.concurrency import run_in_threadpool

from app.insurance import commercial, identity, prebooking_ecw, network_participation


def cms_plan_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"([HRS]\d{4})[- ]?(\d{3})(?:[- ](\d{3}))?", value.strip(), re.I)
    return f"{match[1].upper()}-{match[2]}" + (f"-{match[3]}" if match[3] else "") if match else None



def reconcile_identifiers(values: set[str]) -> dict:
    explicit = {value for value in values if len(value.split("-")) == 3}
    candidates = explicit | {value for value in values if len(value.split("-")) == 2
                              and not any(item.startswith(value + "-") for item in explicit)}
    return {"cms_plan_id": next(iter(candidates)) if len(candidates) == 1 else None,
            "conflict": len(candidates) > 1}

def from_payer(payload: dict) -> dict:
    product = commercial.plan_details(payload)
    candidates = {identifier for value in [product.get("plan_number"), *(product.get("names") or [])]
                  for match in re.finditer(r"\b[HRS]\d{4}[- ]?\d{3}(?:[- ]\d{3})?\b", str(value or ""), re.I)
                  if (identifier := cms_plan_id(match.group()))}
    return {**reconcile_identifiers(candidates), "source": "stedi"}


def from_coverage(policy: dict) -> dict:
    identifiers = {identifier for row in policy.get("plan_classes") or []
                   if row.get("type") == "plan" or isinstance(row.get("type"), list) and "plan" in row["type"]
                   for value in (row.get("name"), row.get("value"))
                   if (identifier := cms_plan_id(value))}
    return {**reconcile_identifiers(identifiers), "source": "ecw_coverage"}


def _bound_card(card: dict, details: dict, payer: dict) -> dict:
    fields = card.get("fields") or {}
    name = str(fields.get("member_name") or "")
    if "," in name:
        last, first = name.split(",", 1)
        name = f"{first.strip()} {last.strip()}"
    expected = f"{details.get('given_name', '')} {details.get('family_name', '')}"
    if (card.get("reference_only") or identity.normalized(name) != identity.normalized(expected)
            or identity.normalized(fields.get("member_id")) != identity.normalized(details["member_id"])
            or not prebooking_ecw.matches_payer(fields.get("payer") or "", payer)
            or fields.get("birth_date") and identity.birth_date(fields["birth_date"]) != details["birth_date"]):
        return {"status": "card_binding_failed"}
    identifier = cms_plan_id(fields.get("cms_plan_id"))
    return {"status": "matched" if identifier else "card_plan_identifier_missing",
            "cms_plan_id": identifier, "source": card.get("source") or "card"}


def _name_visible(text: str, details: dict) -> bool:
    given = re.escape(str(details.get("given_name") or "").strip())
    family = re.escape(str(details.get("family_name") or "").strip())
    if not given or not family:
        return False
    pattern = rf"(?<![A-Za-z])(?:{given}(?:\s+[A-Za-z.'-]+){{0,2}}\s+{family}|{family}\s*,?\s+{given})(?![A-Za-z])"
    return bool(re.search(pattern, text, re.I))


def _visible_plan(contents: list[bytes], details: dict, payer: dict) -> dict:
    """Use independent visible-page OCR layouts and exact card-token binding."""
    from app.insurance import golden, v1_sources
    from app.logs.collection_audit import collection_event

    member = identity.normalized(details["member_id"])
    if not member or not member.isascii():
        return {"status": "card_member_unbound"}
    member_pattern = r"(?<![A-Za-z0-9])" + r"[\s-]*".join(map(re.escape, member)) + r"(?![A-Za-z0-9])"
    payer_labels = {identity.normalized(value) for value in
                    [payer.get("displayName") or "", *(payer.get("names") or [])]
                    if isinstance(value, str) and len(identity.normalized(value)) >= 4}
    verified = []
    phones = []
    for mode in ("6", "11", "3"):
        if len(verified) == 2:
            break
        try:
            pages = [page for content in contents for page in v1_sources.read_pages(
                content, 2, local_ocr_mode=mode, high_resolution_card=True)]
        except (golden.GoldenCaseError, golden.OCRServiceError):
            continue
        text = "\n".join(value for _, value in pages)
        fields, _ = v1_sources.card_fields(pages)
        member_match = bool(re.search(member_pattern, text, re.I))
        name_match = _name_visible(text, details) or identity.normalized(fields.get("member_name")) == identity.normalized(
            f"{details.get('given_name')} {details.get('family_name')}")
        payer_match = any(label in identity.normalized(text) for label in payer_labels)
        dob_match = not fields.get("birth_date") or identity.birth_date(fields["birth_date"]) == details["birth_date"]
        possible = {identifier for match in re.finditer(r"\b[HRS]\d{4}[- ]?\d{3}(?:[- ]\d{3})?\b", text, re.I)
                    if (identifier := cms_plan_id(match.group())) and identity.normalized(match.group()) != member
                    and identity.normalized(match.group()) != identity.normalized(fields.get("group_number"))}
        outcome = ("member_not_matched" if not member_match else "name_not_matched" if not name_match else
                   "payer_not_matched" if not payer_match else "birth_date_mismatch" if not dob_match else
                   "plan_identifier_ambiguous" if len(possible) != 1 else "matched")
        collection_event("prebooking_card_plan_ocr", stage="financial_evidence", outcome=outcome,
                         count=len(possible))
        if member_match and name_match and payer_match and dob_match and possible:
            verified.append(possible)
            phones.append(fields.get("provider_service_phone"))
    # Both independently patient-bound OCR layouts must contain the same
    # unique identifier. A spurious additional OCR candidate does not erase
    # the corroborated printed plan identifier.
    agreed = verified[0] & verified[1] if len(verified) == 2 else set()
    if len(agreed) == 1:
        return {"status": "matched", "cms_plan_id": next(iter(agreed)), "source": "ecw_card_visible",
                "provider_phone": phones[0] if len(phones) == 2 and phones[0] and phones[0] == phones[1] else None}
    return {"status": "card_visible_plan_unverified"}


async def from_card(practice_id: str, details: dict, payer: dict, service_date: str, registered: dict | None = None) -> dict:
    """Read alternate exact-chart card sources when the first lacks the plan."""
    from app.api.routers.commercial_flow import commercial_previsit_card_hints
    from app.insurance import ecw_backend

    found = {"status": "card_not_found"}
    if network_participation.is_nmct_practice(practice_id):
        policy = registered if (registered and registered.get("source") and identity.normalized(registered.get("member_id")) == identity.normalized(details["member_id"])) else await prebooking_ecw._demographic_policy(details, None, service_date)
        chart = ((policy or {}).get("source") or {}).get("_patient_id")
        if chart and identity.normalized((policy or {}).get("member_id")) == identity.normalized(details["member_id"]):
            cards = commercial_previsit_card_hints._latest_ecw_card_set(
                await ecw_backend.insurance_cards(chart, include_bytes=True))
            contents = [item.get("_content") for item in cards]
            if 1 <= len(contents) <= 2 and all(isinstance(content, bytes) and len(content) <= 10_000_000 for content in contents):
                found = await run_in_threadpool(_visible_plan, contents, details, payer)
                if found.get("cms_plan_id"):
                    return {**found, "policy": policy}
                found = {**found, "policy": policy}
            else:
                found = {"status": "card_unreadable_or_not_unique", "policy": policy}
    patient = await run_in_threadpool(prebooking_ecw._linked_patient, practice_id, details, None, True)
    if patient and patient.get("id"):
        card = await commercial_previsit_card_hints._read_card_hints(
            {"practice_id": practice_id, "patient_id": patient["id"]}, patient.get("ecw_patient_id"), find_plan_id=True)
        if card.get("status") == "read":
            alternate = _bound_card(card, details, payer)
            if alternate.get("cms_plan_id"):
                return alternate
    return found
