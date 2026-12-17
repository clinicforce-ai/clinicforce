"""A payer contact and staff script for an unsaved $0 pre-booking decision."""

from __future__ import annotations

import re

from app.insurance import network_participation, stedi_payers
from app.insurance.stedi_benefits.fields import _dates_apply, _stedi_entries

_AETNA_PROVIDER = "https://www.aetna.com/health-care-professionals/claims-payment-reimbursement/electronic-transaction-tools.html"
_BCBSTX_PROVIDER = "https://www.bcbstx.com/provider/claims/claims-eligibility/ivr"


def _phone(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    digits = re.sub(r"\D", "", value)
    if not (10 <= len(digits) <= 15) or not re.fullmatch(r"[+()0-9.\-\s]+", value):
        return None
    return value[:40]


def _contacts(source: dict) -> list:
    contact_info = source.get("contactInformation") or {}
    contacts = contact_info.get("contacts") if isinstance(contact_info, dict) else None
    return [item for group in (source.get("contacts"), contacts) if isinstance(group, list)
            for item in group if isinstance(item, dict)]


def _telephone(source: dict) -> str | None:
    for contact in _contacts(source):
        if str(contact.get("communicationMode") or "").upper() in {"TE", "TELEPHONE"}:
            if phone := _phone(contact.get("communicationNumber")):
                return phone
        for key in ("phoneNumber", "phone", "telephoneNumber"):
            if phone := _phone(contact.get(key)):
                return phone
        for number in contact.get("communicationNumbers") or []:
            if isinstance(number, dict) and (phone := _phone(number.get("number"))):
                return phone
    return None


def payer_phone(payer: dict, payload: dict | None = None) -> str | None:
    """Only use a number explicitly attached to the payer, never a patient contact."""
    sources = [(payload or {}).get("payer"), payer]
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("phoneNumber", "phone", "telephoneNumber"):
            if phone := _phone(source.get(key)):
                return phone
        if phone := _telephone(source):
            return phone
    return None


def _benefits_contact(payload: dict, service_date: str) -> tuple[str, str] | None:
    contacts = set()
    for row in _stedi_entries(payload):
        if "30" not in (row.get("serviceTypeCodes") or []):
            continue
        try:
            if not _dates_apply(row.get("dates") or {}, service_date):
                continue
        except (ValueError, TypeError):
            continue
        for entity in row.get("relatedEntities") or row.get("benefitsRelatedEntities") or []:
            if not isinstance(entity, dict) or str(entity.get("type") or
                    entity.get("entityIdentifier") or "").upper().replace(" ", "_") not in {
                        "PARTY_PERFORMING_VERIFICATION", "THIRD-PARTY_ADMINISTRATOR"}:
                continue
            name = entity.get("name")
            name = name.get("organization") if isinstance(name, dict) else name
            if isinstance(name, str) and name.strip() and (phone := _telephone(entity)):
                contacts.add((name.strip()[:160], phone))
    return next(iter(contacts)) if len(contacts) == 1 else None


def _provider_directory(payer: dict, result: dict) -> tuple[str | None, str | None]:
    payer_id = str(payer.get("primaryPayerId") or payer.get("stediId") or "").upper()
    name = str(payer.get("displayName") or "").casefold()
    product = f"{name} {result.get('plan_name') or ''}".casefold()
    if payer_id == "FKZCT" and ("sbma" in name or "staff benefits" in name):
        return "1-888-505-7724", "https://sbmabenefits.com/providers/"
    if any(word in product for word in ("meritain", "administrator", "bluecard", "medicaid", "chip")):
        return None, None
    if payer_id == "60054" and "aetna" in name and result.get("plan_type"):
        phone = "1-800-624-0756" if result.get("plan_type") == "HMO" or "medicare" in product else "1-888-632-3862"
        return phone, _AETNA_PROVIDER
    if payer_id == "84980" and ("texas" in name or "bcbstx" in name):
        return "1-800-451-0287", _BCBSTX_PROVIDER
    if payer_id == "87726" and "unitedhealthcare" in name:
        return "1-877-842-3210", "https://www.uhcprovider.com/en/contact-us.html"
    if payer_id == "62308" and "cigna" in name and result.get("plan_type") == "PPO":
        return "1-800-882-4462", "https://www.cigna.com/contact-us/contact-numbers"
    return None, None


def guidance(result: dict, payer: dict, selected: list[dict], service_date: str,
             payload: dict | None = None, *, practice_id: str = "") -> dict | None:
    collection = result.get("collection") or {}
    if collection.get("amount_cents") != 0:
        return None
    codes = ", ".join(dict.fromkeys(str(row.get("code")) for row in selected
                                     if row.get("code"))) or "the planned services"
    request = {
        "patient_identity": "Please identify the active plan for this patient and the subscriber relationship.",
        "visit_date": "Please give me the policy dates and any benefit changes that apply on the planned visit date.",
        "provider_access": "Please check whether this provider is enrolled for eligibility under this plan.",
        "payer_route": "Please tell me which payer or benefits administrator handles this policy.",
    }.get(result.get("recovery_reason"))
    if not request:
        request = ("Please identify any applicable billing protection and the correct claim routing."
                   if result.get("qmb_protected") or result.get("deposit_protected")
                   else "Please provide the coverage and applicable cost-sharing terms for this visit.")
    if (network_participation.is_nmct_practice(practice_id)
            and stedi_payers.original_medicare_route(payer)):
        return {"phone": "1-855-252-8782", "name": "Novitas Medicare Part B provider services",
                "source": "https://www.novitas-solutions.com/SupportFiles/webFiles/NovExternal/forms/GI-Request-Part-B.html",
                "script": (f"I’m calling from a Texas clinic about Original Medicare Part B for {codes} "
                           f"on {service_date}. Please direct me to the secure eligibility option. "
                           "I have the clinic’s NPI and can provide the PTAN and tax ID as requested. "
                           "Which beneficiary details are needed through the secure process? "
                           "I need Part B effective dates, remaining deductible, coinsurance, QMB protection, "
                           "and whether Medicare is primary for this service. May I have a reference number?")}
    entity = _benefits_contact(payload, service_date) if payload and result.get("patient_registration") else None
    name, phone = entity or (result.get("payer") or payer.get("displayName"), payer_phone(payer, payload))
    source = None
    if not phone:
        phone, source = _provider_directory(payer, result)
    return {
        "phone": phone,
        "name": name,
        "source": source,
        "script": (f"I am calling from the clinic to check benefits as of {service_date} "
                   f"for {codes}. I can provide the member and provider identifiers through your secure process. "
                   + request +
                   " Please identify the applicable plan, provider network, copay, deductible, coinsurance, "
                   "out-of-pocket limit, any other payer or billing protection, and any referral or authorization "
                   "requirement. What is your name and call reference number?"),
    }
