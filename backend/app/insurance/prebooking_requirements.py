"""Payer requirements for prospective eligibility requests."""

import re
from calendar import monthrange
from datetime import date

from app.insurance import identity, stedi_payers


_MBI_LETTER = "[AC-HJ-KM-NP-RT-Y]"
_MBI = re.compile(rf"[1-9]{_MBI_LETTER}(?:{_MBI_LETTER}|[0-9])[0-9]"
                  rf"{_MBI_LETTER}(?:{_MBI_LETTER}|[0-9])[0-9]{_MBI_LETTER}{{2}}[0-9]{{2}}")


def normalize_member(details: dict, payer: dict) -> dict:
    if not stedi_payers.original_medicare_route(payer):
        return details
    member = details.get("member_id") or ""
    # CMS prints the MBI with separators. Keep validation independent of commercial ID rules.
    corrected = re.sub(r"[ -]", "", member).upper()
    return {**details, "member_id": corrected} if corrected != member else details


def missing(details: dict, payer: dict) -> tuple[str, ...]:
    fields = ["birth_date"]
    if stedi_payers.original_medicare_route(payer):
        member = details.get("member_id") or ""
        if member and not _MBI.fullmatch(member):
            return ("member_format",)
        fields.extend(("member_id", "given_name", "family_name"))
        if details.get("relationship") == "dependent":
            return ("medicare_subscriber",)
    elif details.get("relationship") == "dependent":
        fields.extend(("member_id", "given_name", "family_name", "subscriber_given_name", "subscriber_family_name"))
    elif not details.get("member_id"):
        fields.extend(("given_name", "family_name"))
    return tuple(field for field in fields if not details.get(field))


def same_payer(payload: dict, payer: dict) -> bool:
    if stedi_payers.original_medicare_route(payer):
        return stedi_payers.original_medicare_271(payload) and not (payload.get("dependent") or payload.get("dependents"))
    if stedi_payers.original_medicare_271(payload):
        return False
    ids = {identity.normalized(payer[field]) for field in ("stediId", "primaryPayerId") if payer.get(field)}
    return identity.normalized(payload.get("payerId")) in ids


def date_supported(payer: dict, today: str, service_date: str) -> bool:
    if not stedi_payers.original_medicare_route(payer):
        return True
    day = date.fromisoformat(today)
    year, month = divmod(day.year * 12 + day.month - 1 + 4, 12)
    last_day = min(day.day, monthrange(year, month + 1)[1])
    return date.fromisoformat(service_date) <= date(year, month + 1, last_day)
