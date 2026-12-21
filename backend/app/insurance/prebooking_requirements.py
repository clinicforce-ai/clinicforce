"""Payer requirements for prospective eligibility requests."""

import re
from calendar import monthrange
from datetime import date

from app.insurance import identity, stedi_payers


_MBI_LETTER = "[AC-HJ-KM-NP-RT-Y]"
_MBI = re.compile(rf"[1-9]{_MBI_LETTER}(?:{_MBI_LETTER}|[0-9])[0-9]"
                  rf"{_MBI_LETTER}(?:{_MBI_LETTER}|[0-9])[0-9]{_MBI_LETTER}{{2}}[0-9]{{2}}")


def mbi_format(member: str | None) -> bool:
    """Validate the CMS identifier shape; shape does not establish a payer."""
    return bool(member and _MBI.fullmatch(re.sub(r"[ -]", "", member).upper()))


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
        if member and not mbi_format(member):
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
    return route_contains(payer, payload.get("payerId"))


def route_ids(payer: dict) -> set[str]:
    aliases = payer.get("aliases") if isinstance(payer.get("aliases"), list) else []
    return {identity.normalized(value) for value in (payer.get("stediId"), payer.get("primaryPayerId"), *aliases)
            if isinstance(value, str) and identity.normalized(value)}


def route_contains(payer: dict, identifier: str | None) -> bool:
    """Accept only identifiers corroborated by the selected Stedi directory record."""
    return identity.normalized(identifier) in route_ids(payer)


def same_route(first: dict, second: dict) -> bool:
    """Treat one route's verified Stedi ID aliases as equivalent submissions."""
    return route_contains(first, second.get("stediId")) or route_contains(second, first.get("stediId"))


def bind_route(payload: dict, payer: dict) -> dict:
    """Keep the returned payer ID, plus the independently verified request route."""
    payload = {key: value for key, value in payload.items() if key != "_prebooking_payer_route"}
    if stedi_payers.original_medicare_route(payer):
        return payload
    if not same_payer(payload, payer) or not payer.get("stediId"):
        return payload
    return {**payload, "_prebooking_payer_route": {"route": identity.normalized(payer["stediId"]),
                                                  "returned": identity.normalized(payload["payerId"]),
                                                  "identifiers": sorted(route_ids(payer))}}


def _bound_route(payload: dict) -> dict:
    binding = payload.get("_prebooking_payer_route") or {}
    if isinstance(binding, dict) and binding.get("returned") == identity.normalized(payload.get("payerId")):
        return binding
    return {}


def same_bound_response_payer(first: dict, second: dict) -> bool:
    first_route = _bound_route(first).get("route")
    return bool(first_route and first_route == _bound_route(second).get("route"))


def bound_route_ids(payload: dict) -> set[str]:
    binding = _bound_route(payload)
    return set(binding.get("identifiers") or [])


def member_first(details: dict, payer_id: str) -> bool:
    """A named commercial route can accept a member-ID/DOB-only subscriber inquiry."""
    return bool(payer_id and details.get("member_id") and details.get("birth_date")
                and not details.get("given_name") and not details.get("family_name")
                and details.get("relationship") != "dependent"
                and not stedi_payers.original_medicare_route({"stediId": payer_id}))


def date_supported(payer: dict, today: str, service_date: str) -> bool:
    if not stedi_payers.original_medicare_route(payer):
        return True
    day = date.fromisoformat(today)
    year, month = divmod(day.year * 12 + day.month - 1 + 4, 12)
    last_day = min(day.day, monthrange(year, month + 1)[1])
    return date.fromisoformat(service_date) <= date(year, month + 1, last_day)
