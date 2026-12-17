"""Recover a second policy and prove how it applies to the planned service."""
from __future__ import annotations

import re

from app.insurance import (commercial, prebooking, prebooking_ecw, prebooking_recovery,
                           prebooking_knowledge, prebooking_requirements, stedi_payers)
from app.insurance.stedi_benefits.fields import _dates_apply, _procedure, _stedi_entries, coverage_kind
from app.insurance.stedi_benefits.payer_order import reported_secondary_payer

_MEDIGAP = re.compile(r"^(?:STANDARD\s+)?(?:MEDICARE\s+SUPPLEMENT(?:\s+INSURANCE)?|MEDIGAP)\s+(?:STANDARD\s+)?PLAN\s+([ABCDFGM])$", re.I)
_OFFICE = {"99202", "99203", "99204", "99205", "99212", "99213", "99214", "99215"}


def _same(name: str, route: dict) -> bool:
    return bool(name and prebooking_ecw.matches_payer(name, route))


def _order(primary: dict, secondary: dict, registered: dict, candidate: dict, roles: dict,
           payload: dict, day: str) -> bool:
    if roles.get("status") == "primacy_conflict":
        return False
    if roles.get("primacy_determined"):
        reported = roles.get("payer_roles") or []
        return len(reported) == 2 and all(
            any(item.get("role") == role and _same(item.get("payer_name") or "", route) for item in reported)
            for role, route in (("Primary Payer", primary), ("Secondary Payer", secondary)))
    named = reported_secondary_payer(payload, day) or {}
    first, second = registered.get("order"), candidate.get("order")
    return (type(first) is int and type(second) is int and first < second
            and roles.get("status") not in {"no_cob_found", "no_benefit_overlap"}
            and _same(named.get("payer") or "", secondary))


def _exact_exclusion(payload: dict, line: dict, pos: str, day: str) -> dict | None:
    if line.get("modifiers"):
        return None
    rows = [row for row in _stedi_entries(payload) if _procedure(row) == line["code"]
            and _dates_apply(row.get("dates") or {}, day)
            and pos in {item.get("code") for item in row.get("placesOfService") or [] if isinstance(item, dict)}]
    excluded = [row for row in rows if row.get("code") == "I" and not row.get("messages")
                and coverage_kind(row, payload) != "supplementary"]
    adverse = any(row.get("code") not in {"I", "D"} for row in rows)
    return excluded[0] if len(excluded) == 1 and not adverse else None


def _standard_medigap(payload: dict) -> str | None:
    """Accept only one named standard policy. An unspecified Plan G is ambiguous."""
    names = commercial.plan_details(payload).get("names") or []
    if len(names) != 1:
        return None
    match = _MEDIGAP.fullmatch(" ".join(names[0].split()))
    if not match or match[1].upper() in {"F", "G"} and not re.search(r"\bSTANDARD\b", names[0], re.I):
        return None
    for row in _stedi_entries(payload):
        if row.get("code") in {"C", "F", "I"}:
            return None  # A separate deductible, limitation, or exclusion needs its own decision.
    return match.group(1).upper()


async def verify(client, payer: dict, primary: dict, details: dict, provider: dict, registered: dict,
                 order: dict, day: str, inquiry_date: str | None, context: dict, lines: list[dict],
                 ids: list[str]) -> dict | None:
    """Use eCW only to identify candidate policies. Stedi verifies their terms."""
    policies = registered.get("other_policies") or []
    settings = getattr(client, "settings", None)
    if (len(policies) > 1 or not settings or not settings.api_key
            or not prebooking.matches_identity(primary, details) or not prebooking_requirements.same_payer(primary, payer)):
        return None
    candidate = policies[0] if policies else {}
    reported = reported_secondary_payer(primary, day) or {}
    name = candidate.get("insurer_text") or reported.get("payer")
    if not isinstance(name, str) or not name.strip():
        return None
    api_key = settings.api_key
    route = await stedi_payers.search_payer(name, [], api_key, transport=client.transport)
    if not route or not _same(name, route) or route.get("stediId") == payer.get("stediId"):
        return None
    if candidate:
        fields = ("member_id", "given_name", "family_name", "relationship", "subscriber_given_name",
                  "subscriber_family_name", "subscriber_birth_date")
        scope = {**details, **{key: candidate.get(key) for key in fields}}
    else:
        npi = context.get("rendering_npi")
        if not npi:
            return None
        discovered = await prebooking_recovery.discover(details, npi, api_key, day, payer, replacement=True,
                                                       named_payer=name, transport=client.transport)
        if not discovered or discovered[1].get("stediId") != route["stediId"]:
            return {"payer": route, "ordered": False, "payer_payload": {}, "status": "secondary_member_unconfirmed"}
        scope, _ = discovered
    scope = prebooking_requirements.normalize_member(scope, route)
    if (route.get("transactionSupport") or {}).get("eligibilityCheck") == "NOT_SUPPORTED":
        return {"payer": route, "ordered": _order(payer, route, registered, candidate, order, primary, day),
                "payer_payload": {}, "status": "secondary_eligibility_unconfirmed"}
    secondary_provider, reply = await prebooking_recovery.general_check(client, scope, route,
        context.get("rendering_npi"), context.get("billing_npi"), api_key, inquiry_date, ids)
    evidence = prebooking_recovery.payload_of(reply)
    result = {"payer": route, "ordered": _order(payer, route, registered, candidate, order, primary, day),
              "status": "secondary_eligibility_unconfirmed", "payer_payload": {}}
    if (reply.get("outcome") != "complete" or not prebooking_requirements.same_payer(evidence, route)
            or (evidence.get("provider") or {}).get("npi") != secondary_provider.get("npi")
            or not prebooking.matches_identity(evidence, scope) or commercial.eligibility_errors(evidence)):
        return result
    result["payer_payload"] = evidence
    if re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", str(evidence.get("id") or "")):
        result["check_id"] = evidence["id"]
    active = prebooking.evaluate(evidence, scope, day)["status"] == "active_today"
    # Some supplemental responses classify the active 271 rows as supplementary.
    medigap = _standard_medigap(evidence)
    if medigap and not active:
        active = any(row.get("code") in {"status", "1"} and
                     str(row.get("status") or row.get("name") or "").upper().replace(" ", "_") in {"ACTIVE_COVERAGE", "ACTIVE"}
                     and _dates_apply(row.get("dates") or {}, day) for row in _stedi_entries(evidence))
    if not active or inquiry_date and not prebooking.confirmed_service_category(
            evidence, "30", day, lines, secondary_provider, context, explicit_date=True):
        return result
    result["status"] = "secondary_verified" if result["ordered"] else "payer_order_unconfirmed"
    if not result["ordered"]:
        return result
    if (medigap and stedi_payers.original_medicare_route(payer) and context.get("place_of_service") == "11"
            and len(lines) == 1 and lines[0]["code"] in _OFFICE and not lines[0].get("modifiers")):
        result.update(mode="standard_medigap", plan=medigap, status="secondary_terms_verified",
                      rule_source=prebooking_knowledge.SOURCES["cms_medigap"],
                      evidence_ids=[row["evidence_path"] for row in _stedi_entries(evidence)
                                    if row.get("code") in {"1", "status"} and "30" in row.get("serviceTypeCodes", [])])
    else:
        pos = context.get("place_of_service")
        proof = []
        for line in lines:
            exclusion = _exact_exclusion(evidence, line, pos, day)
            if not exclusion and pos and not line.get("modifiers") and not stedi_payers.original_medicare_route(route):
                reply = await prebooking_recovery.check(client, scope, route, secondary_provider, inquiry_date,
                    ids, "30", procedure=line, pos=pos)
                if prebooking_recovery.failure_kind(reply) == "uncertain_submission":
                    break
                fresh = prebooking_recovery.payload_of(reply)
                if (reply.get("outcome") == "complete" and prebooking.matches_identity(fresh, scope)
                        and prebooking_requirements.same_payer(fresh, route)
                        and (fresh.get("provider") or {}).get("npi") == secondary_provider.get("npi")
                        and not prebooking_recovery.warning_actions(fresh)
                        and not commercial.eligibility_errors(fresh)):
                    exclusion = _exact_exclusion(fresh, line, pos, day)
            proof.append(exclusion)
        if proof and len(proof) == len(lines) and all(proof) and not stedi_payers.original_medicare_route(route):
            result.update(mode="no_secondary_service_coverage", status="secondary_terms_verified",
                          evidence_ids=[row["evidence_path"] for row in proof])
    return result
