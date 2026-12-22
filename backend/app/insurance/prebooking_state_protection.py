"""Verify Texas Medicaid protection through the existing acute eligibility route."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone

from app.insurance import (commercial, identity, prebooking, prebooking_271, prebooking_recovery,
                           prebooking_requirements, prebooking_transaction_lookup, stedi_payers)
from app.insurance.prebooking_hets import _day, _period_applies
from app.insurance.prebooking_protection_identity import STATE_PAYER, state_payer, state_pcn
from app.logs.collection_audit import collection_event

# D00016 identifies the program in EB05. TIERS describes QM broadly, including
# SLMB; the generic X12 expansion of QM is not by itself proof of QMB.
_QMB = re.compile(r"(?:QMB|MQMB|QUALIFIED MEDICARE BENEFICIARY|QUAL MEDICARE BENE|140 MCAID QUAL MEDICARE BENE)", re.I)
_PREMIUM_ONLY = re.compile(r"\b(?:SLMB|QI(?:[- ]?1)?|QDWI|SPECIFIED LOW[- ]INCOME MEDICARE BENEFICIARY|QUALIFIED INDIVIDUAL)\b", re.I)
_NEGATIVE = re.compile(r"(?:QMB STATUS[: ]+(?:NOT QMB|NO|N)|NOT (?:A )?QUALIFIED MEDICARE BENEFICIARY)[.]?", re.I)


def _complete(raw: list[list[str]]) -> bool:
    starts = [index for index, row in enumerate(raw) if row[0] == "ST"]
    ends = [index for index, row in enumerate(raw) if row[0] == "SE"]
    if len(starts) != 1 or len(ends) != 1:
        return False
    opening, closing = raw[starts[0]], raw[ends[0]]
    return (opening[:2] == ["ST", "271"] and len(opening) >= 3 and len(closing) >= 3
            and opening[2] == closing[2] and closing[1] == str(ends[0] - starts[0] + 1))


def _program_rows(raw: list[list[str]], repeat: str) -> list[dict]:
    rows, loop, row, related = [], "", None, False
    for index, segment in enumerate(raw):
        if segment[0] == "HL":
            loop, row, related = segment[3] if len(segment) > 3 else "", None, False
        elif loop != "22":
            continue
        elif segment[0] == "EB":
            row, related = None, False
            if len(segment) > 4 and segment[1] in {"1", "6"} and "30" in segment[3].split(repeat):
                row = {"index": index, "status": segment[1], "type": segment[4],
                       "label": segment[5] if len(segment) > 5 else "", "messages": [], "dates": {}}
                rows.append(row)
        elif row is not None and segment[:2] == ["LS", "2120"]:
            related = True
        elif row is not None and segment[:2] == ["LE", "2120"]:
            related = False
        elif row is not None and not related and segment[0] == "MSG" and len(segment) > 1:
            row["messages"].append(segment[1].strip())
        elif row is not None and not related and segment[0] == "DTP" and len(segment) > 1 and segment[1] in {"356", "357"}:
            if (len(segment) != 4 or segment[2] != "D8" or not re.fullmatch(r"\d{8}", segment[3])
                    or segment[1] in row["dates"]):
                row["invalid"] = True
            else:
                row["dates"][segment[1]] = segment[3]
    return rows


def scoped_state_protection(source: dict, details: dict, route: dict, npi: str, day: str,
                            *, request_date_verified: bool, texas_residence: bool) -> dict:
    """Interpret only explicit, current program evidence from the verified state route."""
    unconfirmed = {"status": "unconfirmed", "source": "Texas Medicaid"}
    if (not state_payer(route) or not request_date_verified or not state_pcn(details.get("member_id"))
            or not prebooking_requirements.same_payer(source, route)
            or (source.get("provider") or {}).get("npi") != npi
            or commercial.eligibility_errors(source) or prebooking_recovery.warning_actions(source)
            or prebooking_271.rejection_rows(source) or not prebooking.matches_identity(source, details)):
        return unconfirmed
    source = prebooking_requirements.bind_route(source, route)
    raw_identity = prebooking_271.medicare_subscriber_identity(source, details)
    raw, _, repeat = prebooking_271._segments(source.get("x12"))
    if (not raw_identity or any(identity.normalized(raw_identity.get(key)) != identity.normalized(details.get(key))
                               for key in ("given_name", "family_name"))
            or prebooking_271.raw_provider_npis(source) != {npi} or not _complete(raw)):
        return unconfirmed
    check_id = source.get("id")
    if not isinstance(check_id, str) or not re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", check_id):
        return unconfirmed
    terms = commercial.normalize_stedi_271(source, "30", False, service_date=day)
    if terms.get("service_date_matches") is False or terms.get("coverage_dates_invalid"):
        return unconfirmed
    positive, negative, premium, unclear = [], [], [], False
    for row in _program_rows(raw, repeat):
        label = row["label"]
        messages = row["messages"]
        dates = row["dates"]
        explicit_negative = bool(_NEGATIVE.fullmatch(label) or any(_NEGATIVE.fullmatch(note) for note in messages))
        programs = {token.strip().upper() for note in messages for token in note.split(",")}
        protected = bool(not explicit_negative and any(_QMB.fullmatch(value.strip()) for value in [label, *messages]) or "TP24" in programs)
        premiums_only = bool(_PREMIUM_ONLY.search(label) or programs & {"TP23", "TP25", "TP26"})
        if (row["type"] == "QM" or any(re.search(r"\b(?:QMB|MQMB|QUALIFIED MEDICARE BENEFICIARY)\b", text, re.I) for text in [label, *messages])) and not (protected or premiums_only or explicit_negative):
            unclear = True
        if not (protected or explicit_negative or premiums_only):
            continue
        if row.get("invalid") or not dates.get("356"):
            unclear = True
            continue
        try:
            if dates.get("357") and _day(dates["357"]) < _day(dates["356"]):
                unclear = True
                continue
            _day(dates["356"])
        except ValueError:
            unclear = True
            continue
        if not _period_applies({"start": dates["356"], "end": dates.get("357")}, day):
            continue
        if row["status"] != "1":
            unclear = True
            continue
        path = f"TMHP:raw:EB[{row['index']}]"
        if protected:
            positive.append(path)
        if explicit_negative:
            negative.append(path)
        if premiums_only:
            premium.append(path)
    # Protect a current QMB assertion even if another row conflicts. Never use
    # generic state ineligibility or a bare QM flag as a negative determination.
    if positive:
        status, paths = "qmb", positive
    elif texas_residence and not unclear and negative:
        status, paths = "not_qmb", negative
    else:
        # Acute eligibility is not a verified comprehensive TIERS MSP listing.
        # Premium-only rows can inform research but do not independently clear QMB.
        return {**unconfirmed, "premium_only_evidence": bool(premium)}
    collection_event("prebooking_medicare_protection", stage="financial_evidence", source="Texas Medicaid",
                     outcome=status, count=len(paths))
    return {"status": status, "source": "Texas Medicaid", "service_date": day, "reference": check_id,
            "evidence_ids": paths, "verified_at": datetime.now(timezone.utc).isoformat()}


async def verify(client, details: dict, context: dict, day: str, inquiry_date: str | None,
                 ids: list[str], pcn: str, *, texas_residence: bool, receipts: list[dict] | None = None) -> dict | None:
    """Use only the supported acute route and an independently identified PCN."""
    settings = getattr(client, "settings", None)
    npi = context.get("billing_npi")
    if not settings or not settings.api_key or not state_pcn(pcn) or not npi:
        return None
    route = await stedi_payers.search_payer("", [STATE_PAYER["stediId"]], settings.api_key, transport=client.transport)
    if not route or not state_payer(route) or (route.get("transactionSupport") or {}).get("eligibilityCheck") != "SUPPORTED":
        return {"status": "unconfirmed", "reason": "state_route_unavailable"}
    scope = {**details, "member_id": pcn, "relationship": "self"}
    scope.pop("_prebooking_prior_general_reply", None)
    requested_provider = {"npi": npi}
    if scope.get("remote_pos"):
        requested_provider["prebooking_pos"] = scope["remote_pos"]
    body = prebooking.request_body(scope, route, requested_provider, service_date=inquiry_date)
    aliases = {identifier: identity.normalized(route["stediId"]) for identifier in prebooking_requirements.route_ids(route)}
    try:
        retained = await asyncio.wait_for(prebooking_transaction_lookup.retained_exact(client, body, day=day, aliases=aliases), 12)
    except asyncio.TimeoutError:
        retained = None
    if retained is None:
        return {"status": "unconfirmed", "reason": "state_retained_history_unavailable"}

    def assess(payload):
        if (not (payload.get("provider") or {}).get("npi") and prebooking_271.raw_provider_npis(payload) <= {npi}
                and prebooking_requirements.same_payer(payload, route) and prebooking.matches_identity(payload, scope)):
            payload = {**payload, "provider": {**(payload.get("provider") or {}), "npi": npi}}
        if receipts is not None:
            receipts.append(payload)
        return scoped_state_protection(payload, scope, route, npi, day, request_date_verified=True,
                                       texas_residence=texas_residence)

    if retained:
        for payload in retained:
            prebooking_recovery.track_check(ids, {"payload": payload})
        proofs = [assess(payload) for payload in retained]
        statuses = {proof["status"] for proof in proofs}
        if statuses in ({"qmb"}, {"not_qmb"}):
            return proofs[0]
        return {"status": "unconfirmed", "reason": "state_protection_conflict"}
    provider, reply = await prebooking_recovery.general_check(client, scope, route, npi, npi, settings.api_key,
                                                               inquiry_date, ids, retained_lookup=False)
    if reply.get("outcome") != "complete" or provider.get("npi") != npi:
        return {"status": "unconfirmed", "reason": "state_inquiry_unavailable"}
    return assess(prebooking_recovery.payload_of(reply))
