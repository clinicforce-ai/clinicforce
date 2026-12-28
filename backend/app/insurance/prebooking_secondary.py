"""Recover a second policy and prove how it applies to the planned service."""
from __future__ import annotations

import re
from datetime import datetime, timezone

from app.insurance import (commercial, identity, insurance_product, prebooking, prebooking_ecw, prebooking_recovery,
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


def _explicit_secondary_payment(payload: dict, day: str) -> tuple[str, list[str]] | None:
    """An ordinary secondary copay is not a percentage of the primary share."""
    from decimal import Decimal
    from app.insurance.stedi_benefits.fields import _benefit_notes
    rows = [row for row in _stedi_entries(payload) if _dates_apply(row.get("dates") or {}, day)]
    if any(row.get("code") in {"C", "F", "I", "Y"} for row in rows):
        return None
    matches = []
    for row in rows:
        if "30" not in row.get("serviceTypeCodes", []) or _procedure(row):
            continue
        for note in _benefit_notes(row):
            match = re.fullmatch(r"SECONDARY PAYS (\d+(?:\.\d+)?)% OF PRIMARY (?:PLAN )?MEMBER COST SHARING; NO SEPARATE DEDUCTIBLE OR LIMIT", note.strip(), re.I)
            if match and 0 <= Decimal(match[1]) <= 100:
                matches.append((format(Decimal(match[1]).normalize(), "f"), row["evidence_path"]))
    if matches and len({percent for percent, _ in matches}) == 1:
        return matches[0][0], [source for _, source in matches]
    return None


def _covered_professional_line(primary: dict, line: dict, day: str) -> bool:
    if line.get("modifiers"):
        return False
    if line["code"] in _OFFICE:
        return True
    evidence = (primary.get("_procedure_payloads") or {}).get(line.get("id")) or primary
    rows = [row for row in _stedi_entries(evidence) if _procedure(row) == line["code"]
            and _dates_apply(row.get("dates") or {}, day)
            and "11" in {item.get("code") for item in row.get("placesOfService") or [] if isinstance(item, dict)}]
    return (any(row.get("code") == "1" for row in rows)
            and not any(row.get("code") in {"I", "F", "Y"} for row in rows))


async def verify(client, payer: dict, primary: dict, details: dict, provider: dict, registered: dict,
                 order: dict, day: str, inquiry_date: str | None, context: dict, lines: list[dict],
                 ids: list[str]) -> dict | None:
    """Use eCW only to identify candidate policies. Stedi verifies their terms."""
    policies = registered.get("other_policies") or []
    settings = getattr(client, "settings", None)
    if (not settings or not settings.api_key or primary.get("_prebooking_hets_msp")
            or not prebooking.matches_identity(primary, details) or not prebooking_requirements.same_payer(primary, payer)):
        return None
    reported = reported_secondary_payer(primary, day) or {}
    if len(policies) > 1:
        # A named secondary can be investigated without guessing between policies.
        named = reported.get("payer") or next((item.get("payer_name") for item in order.get("payer_roles") or []
                                                if item.get("role") == "Secondary Payer"), None)
        matches = [item for item in policies if named and item.get("insurer_text")
                   and commercial._key(item["insurer_text"]) == commercial._key(named)]
        if len(matches) != 1:
            return {"status": "secondary_policy_order_unresolved", "ordered": False, "payer_payload": {}}
        candidate = matches[0]
    else:
        candidate = policies[0] if policies else {}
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
    from app.insurance import prebooking_state_protection
    from app.insurance.prebooking_cash import public_program_reported
    public_primary = public_program_reported(primary, commercial.plan_details(primary))
    from app.insurance.prebooking_protection_identity import state_payer, state_pcn
    state_route = state_payer(route)
    if state_route and (not state_pcn(scope.get("member_id")) or any(
            identity.normalized(scope.get(key)) != identity.normalized(details.get(key)) for key in ("given_name", "family_name"))):
        return {"payer": route, "ordered": False, "payer_payload": {}, "status": "secondary_member_unconfirmed"}
    result = {"payer": route, "ordered": _order(payer, route, registered, candidate, order, primary, day),
              "status": "secondary_eligibility_unconfirmed", "payer_payload": {}}
    if state_route:
        address = prebooking.patient_address(primary, details) or {}
        receipts = []
        proof = await prebooking_state_protection.verify(client, scope, context, day, inquiry_date, ids, scope["member_id"],
            texas_residence=str(address.get("state") or "").upper() == "TX", receipts=receipts)
        if public_primary and proof and proof["status"] == "qmb":
            result.update(mode="verified_qmb_protection", status="secondary_qmb_verified", evidence_ids=proof["evidence_ids"], protection=proof)
            return result
        if public_primary and proof and proof["status"] == "not_qmb":
            result["protection"] = proof
        if len(receipts) != 1:
            return result
        secondary_provider, reply = {"npi": context.get("billing_npi")}, {"outcome": "complete", "payload": receipts[0]}
    else:
        secondary_provider, reply = await prebooking_recovery.general_check(client, scope, route,
            context.get("rendering_npi"), context.get("billing_npi"), api_key, inquiry_date, ids)
    evidence = prebooking_recovery.payload_of(reply)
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
    secondary_terms = commercial.normalize_stedi_271(evidence, "30", False, service_date=day)
    if (not state_route and public_primary
            and secondary_terms.get("qmb_status") == "protected" and secondary_terms.get("qmb_evidence_ids")):
        result.update(mode="verified_qmb_protection", status="secondary_qmb_verified",
                      evidence_ids=secondary_terms["qmb_evidence_ids"])
        return result
    if not result["ordered"]:
        return result
    if len(policies) > 1:
        result.update(status="additional_policy_order_unresolved", ordered=False)
        return result
    if (medigap and stedi_payers.original_medicare_route(payer) and context.get("place_of_service") == "11"
            and lines and all(_covered_professional_line(primary, line, day) for line in lines)):
        result.update(mode="standard_medigap", plan=medigap, status="secondary_terms_verified",
                      rule_source=prebooking_knowledge.SOURCES["cms_medigap"],
                      evidence_ids=[row["evidence_path"] for row in _stedi_entries(evidence)
                                    if row.get("code") in {"1", "status"} and "30" in row.get("serviceTypeCodes", [])])
    elif payment := _explicit_secondary_payment(evidence, day):
        percent, proof = payment
        result.update(mode="verified_secondary_percentage", percent=percent, status="secondary_terms_verified",
                      evidence_ids=proof)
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
    # A verified second plan can leave the residual unknown.
    if (not result.get("mode") and result.get("check_id") and not state_route and not medigap
            and not public_primary and not public_program_reported(evidence, commercial.plan_details(evidence))
            and not stedi_payers.original_medicare_route(route)
            and not any(secondary_terms.get(key) for key in ("source_errors", "coverage_dates_invalid",
                "coverage_status_conflict", "has_secondary", "reported_secondary_payer"))
            and secondary_terms.get("qmb_status") != "protected"):
        if all(insurance_product.classify(commercial.plan_details(payload).get("names"),
                payer_id=info["stediId"]) == "commercial" for payload, info in ((primary, payer), (evidence, route))):
            result.update(mode="commercial_secondary_pending", evidence_ids=[result["check_id"]])
    return result


def residual_cents(calculation: dict, coordination: dict) -> int:
    """Reconcile each primary-priced line against a verified secondary rule."""
    from decimal import Decimal, ROUND_HALF_UP
    primary = calculation["patient_cents"]
    if coordination.get("mode") == "standard_medigap":
        return 0 if coordination["plan"] in {"C", "F"} else calculation["charged_deductible_cents"]
    percent = Decimal(coordination["percent"])
    secondary = int((Decimal(primary) * percent / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return primary - secondary


def medicare_member_identifier(payload: dict, details: dict) -> str | None:
    """Use only a Medicare identifier returned for this exact primary patient."""
    identifiers = medicare_member_identifiers(payload, details)
    return next(iter(identifiers)) if len(identifiers) == 1 else None


def protection_relevant(payload: dict) -> bool:
    from app.insurance.prebooking_cash import public_program_reported

    return public_program_reported(payload, commercial.plan_details(payload))


def medicare_member_identifiers(payload: dict, details: dict, *, require_public_program: bool = True,
                               include_related_sources: bool = True) -> set[str]:
    """Read all distinct, documented Medicare identifiers for a bound person."""
    from app.insurance import prebooking_271
    from app.insurance.prebooking_requirements import _MBI
    from app.insurance.prebooking_cash import public_program_reported

    sources = [payload]
    if include_related_sources:
        sources.extend((payload.get("_service_payloads") or {}).values())
        sources.extend((payload.get("_procedure_payloads") or {}).values())
        if isinstance(payload.get("_prebooking_protection_payload"), dict):
            sources.append(payload["_prebooking_protection_payload"])
    identifiers = set()
    for source in sources:
        if (not prebooking.matches_identity(source, details) or commercial.eligibility_errors(source)
                or prebooking_271.rejection_rows(source)
                or require_public_program and not public_program_reported(source, commercial.plan_details(source))):
            continue
        raw_subscriber = prebooking_271._raw_self_subscriber(source)
        if raw_subscriber and not prebooking_271.medicare_subscriber_identity(source, details):
            continue  # A contradictory raw identity invalidates structured identifiers too.
        # The raw subscriber's REF*F6 is an independent documented MBI source.
        # Reconcile it with every structured candidate; conflicting identifiers
        # cannot authorize a new HETS inquiry.
        if npi := (source.get("provider") or {}).get("npi"):
            identifiers.update(prebooking_271.raw_medicare_aliases(source, details, npi))
        if stedi_payers.original_medicare_271(source) and prebooking_requirements.mbi_format(details.get("member_id")):
            identifiers.add(identity.normalized(details["member_id"]).upper())
        person = source.get("dependent") or source.get("subscriber") or {}
        evidence = [person.get("additionalInformation") or {}]
        rows = _stedi_entries(source)
        evidence.extend(row.get("additionalInformation") or {} for row in rows
                        if row.get("code") == "R")
        # Stedi also documents legacy HIC-number locations in the 271. A
        # syntactically valid number is only an inquiry identifier. HETS must
        # still establish current entitlement and billing protection.
        if not (source.get("dependent") or source.get("dependents")):
            evidence.append(source.get("planInformation") or {})
            evidence.extend(row.get("benefitsAdditionalInformation") or {} for row in rows
                            if coverage_kind(row, source) != "supplementary")
        for item in evidence:
            if not isinstance(item, dict):
                continue
            for key in ("mbi", "hicNumber"):
                member = re.sub(r"[ -]", "", str(item.get(key) or "")).upper()
                if _MBI.fullmatch(member):
                    identifiers.add(member)
    return identifiers


def _hets_suffix_scope(source: dict, scope: dict, primary: dict, npi: str, day: str) -> dict | None:
    """Recognize one documented generational suffix in an exact CMS request/response pair."""
    from app.insurance import prebooking_271

    returned = prebooking_271.medicare_subscriber_identity(source, scope)
    if (not returned or prebooking_271.raw_provider_npis(source) != {npi}
            or identity.normalized(returned.get("given_name")) != identity.normalized(scope.get("given_name"))):
        return None
    pattern = r"(.+?)[\s,]+(JR|SR|II|III|IV|V|VI)\.?"
    def surname(value):
        text = str(value or "").strip()
        match = re.fullmatch(pattern, text, re.I)
        return (identity.normalized(match[1]), match[2].upper()) if match else (identity.normalized(text), "")
    requested_name, requested_suffix = surname(scope.get("family_name"))
    returned_name, returned_suffix = surname(returned.get("family_name"))
    if not requested_name or requested_name != returned_name or requested_suffix == returned_suffix:
        return None
    if requested_suffix and returned_suffix:
        return None
    raw, _, repeat = prebooking_271._segments(source.get("x12"))
    explicit_values = [scope.get("subscriber_name_suffix"), *((((item.get("subscriber") or {}).get("name") or {}).get("person") or {}).get("suffix")
                        for item in (primary, source)), *(row[7] for row in raw if row[:3] == ["NM1", "IL", "1"] and len(row) > 7)]
    if {identity.normalized(value).upper() for value in explicit_values if value} - {requested_suffix or returned_suffix}:
        return None
    return returned if _complete_hets_for_request_date(raw, repeat, day) else None


async def verify_medicare_protection(client, payload: dict, details: dict, context: dict,
                                     day: str, inquiry_date: str | None, ids: list[str],
                                     *, verified_member: str | None = None) -> dict | None:
    """Use HETS entitlement and dated QMB enrollment as a protection check.

    A Medicare Advantage payer's member-bound MBI can establish the beneficiary
    for this inquiry. The response is never used as the MA plan's allowance or
    cost sharing, and a failed/incomplete HETS check cannot clear protection.
    """
    identifiers = medicare_member_identifiers(payload, details)
    if verified_member:
        identifiers.add(verified_member)
    if len(identifiers) > 1:
        return {"status": "unconfirmed", "reason": "medicare_identifier_conflict"}
    member = next(iter(identifiers), None)
    settings = getattr(client, "settings", None)
    if not member or not settings or not settings.api_key or not context.get("billing_npi"):
        return None
    route = await stedi_payers.search_payer("", ["CMS"], settings.api_key, transport=client.transport)
    if not stedi_payers.original_medicare_route(route):
        return None
    scope = {**details, "member_id": member, "relationship": "self"}
    from app.core import clinic_store
    from app.insurance import identity, prebooking_271, prebooking_transaction_lookup
    from app.logs.collection_audit import collection_event
    import asyncio

    npi = context["billing_npi"]
    if not clinic_store.valid_npi(npi) or prebooking_requirements.missing(scope, route):
        return None

    def assess(source):
        if not (source.get("provider") or {}).get("npi") and prebooking_271.raw_provider_npis(source) == {npi}:
            source = {**source, "provider": {**(source.get("provider") or {}), "npi": npi}}
        scoped = scope
        source = prebooking_271.recover_self_subscriber(source, scope, npi)
        suffix_reconciled = False
        if (not prebooking.matches_identity(source, scope) and prebooking_requirements.same_payer(source, route)
                and (reconciled := _hets_suffix_scope(source, scope, payload, npi, day))):
            scoped, suffix_reconciled = reconciled, True
            source = {key: value for key, value in source.items() if key != "_prebooking_identity_conflict"}
        if (not prebooking_requirements.same_payer(source, route)
                or (source.get("provider") or {}).get("npi") != npi
                or not prebooking.matches_identity(source, scoped) or commercial.eligibility_errors(source)
                or prebooking_recovery.warning_actions(source)):
            return {"status": "unconfirmed"}
        # Both the exact retained lookup and the completed general check are
        # correlated to the original request for this member, provider and date.
        proof = scoped_hets_protection(source, scoped, npi, day, inquiry_date, request_date_verified=True)
        if suffix_reconciled and proof.get("evidence_ids"):
            proof["evidence_ids"].append("HETS:verified_generational_suffix")
        return proof

    if stedi_payers.original_medicare_271(payload):
        # The active primary HETS reply already covers this exact inquiry. A
        # QMB history gap requires independent evidence rather than repetition.
        return assess(payload)

    # Multiple exact retained HETS receipts can differ in unrelated financial
    # details. Reconcile their protection assertions independently, without
    # selecting a financial reply or widening request/date/provider scope.
    requested_provider = {"npi": npi}
    if scope.get("remote_pos"):
        requested_provider["prebooking_pos"] = scope["remote_pos"]
    body = prebooking.request_body(scope, route, requested_provider, service_date=inquiry_date)
    aliases = {value: identity.normalized(route["stediId"]) for value in prebooking_requirements.route_ids(route)}
    try:
        retained = await asyncio.wait_for(prebooking_transaction_lookup.retained_exact(
            client, body, day=day, aliases=aliases), 12)
    except asyncio.TimeoutError:
        retained = None
    if retained is None:
        return {"status": "unconfirmed", "reason": "retained_hets_history_unavailable"}
    if retained:
        proofs = [assess(source) for source in retained]
        for source in retained:
            prebooking_recovery.track_check(ids, {"payload": source})
        statuses = {proof["status"] for proof in proofs}
        if statuses in ({"qmb"}, {"not_qmb"}):
            collection_event("prebooking_medicare_protection", stage="financial_evidence", source="retained_hets",
                             outcome=proofs[0]["status"], count=len(proofs))
            return {**proofs[0], "corroborating_receipts": [proof["reference"] for proof in proofs]}
        collection_event("prebooking_medicare_protection", stage="financial_evidence", source="retained_hets",
                         outcome="unconfirmed", count=len(proofs))
        return {"status": "unconfirmed"}

    provider, reply = await prebooking_recovery.general_check(client, scope, route, context.get("rendering_npi"),
        npi, settings.api_key, inquiry_date, ids, retained_lookup=False)
    if reply.get("outcome") != "complete" or provider.get("npi") != npi:
        return {"status": "unconfirmed"}
    return assess(prebooking_recovery.payload_of(reply))


def _complete_hets_for_request_date(raw: list[list[str]], repeat: str, day: str) -> bool:
    """An absent service echo is usable only in a complete, uncontradicted 271."""
    from app.insurance.prebooking_hets import _period_applies

    starts = [index for index, row in enumerate(raw) if row[0] == "ST"]
    ends = [index for index, row in enumerate(raw) if row[0] == "SE"]
    if len(starts) != 1 or len(ends) != 1:
        return False
    opening, closing = raw[starts[0]], raw[ends[0]]
    if (opening[:2] != ["ST", "271"] or len(opening) < 3 or len(closing) < 3
            or opening[2] != closing[2] or closing[1] != str(ends[0] - starts[0] + 1)):
        return False
    medical = False
    for row in raw[starts[0]:ends[0] + 1]:
        if row[:2] == ["EB", "1"] and len(row) > 4 and row[4] == "MB" and "30" in row[3].split(repeat):
            medical = True
        if row[:2] == ["DTP", "472"]:
            if len(row) < 4 or row[2] not in {"D8", "RD8"}:
                return False
            form = r"\d{8}" if row[2] == "D8" else r"\d{8}-\d{8}"
            window = {"start": row[3], "end": row[3]} if row[2] == "D8" else row[3]
            if not re.fullmatch(form, row[3]) or not _period_applies(window, day):
                return False
    return medical


def scoped_hets_protection(source: dict, scope: dict, npi: str, day: str, inquiry_date: str | None,
                           *, request_date_verified: bool = False) -> dict:
    """Assess QMB on an already bound HETS response without another payer check."""
    from app.insurance import identity, prebooking_271
    from app.insurance.stedi_benefits.qmb import current_ids, reported
    from app.logs.collection_audit import collection_event

    if prebooking_recovery.warning_actions(source) or prebooking_271.rejection_rows(source):
        return {"status": "unconfirmed"}
    source = prebooking_271.recover(source, scope, npi) or source
    qmb = current_ids(source, day)
    check_id = source.get("id")
    if not isinstance(check_id, str) or not re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", check_id):
        return {"status": "unconfirmed"}
    if qmb:
        collection_event("prebooking_medicare_protection", stage="financial_evidence", source="CMS HETS", outcome="qmb", count=len(qmb))
        return {"status": "qmb", "service_date": day, "reference": check_id, "evidence_ids": qmb}
    # HETS specifies QMB enrollment periods when they apply. For a valid,
    # patient/provider-bound general medical response with active Part B and
    # no reported QMB history, absence is an authoritative current indication.
    # Historical or malformed QMB rows require further verification.
    raw, _, repeat = prebooking_271._segments(source.get("x12"))
    has_qmb_raw = any(row[:1] == ["EB"] and len(row) > 4 and row[4] == "QM" for row in raw)
    raw_identity = prebooking_271.medicare_subscriber_identity(source, scope)
    terms = commercial.normalize_stedi_271(source, "30", False, service_date=day)
    # HETS returns the enrollment periods intersecting the requested year/date.
    # A complete, exact request-bound 271 can therefore establish absence of
    # QMB even when it omits a redundant service-date echo. Do not use this
    # proof for pricing or to override a contradictory response date.
    request_date_clearance = bool(inquiry_date == day and request_date_verified
        and terms.get("service_date_matches") is None and _complete_hets_for_request_date(raw, repeat, day))
    if (not raw_identity or prebooking_271.raw_provider_npis(source) != {npi}
            or any(identity.normalized(raw_identity.get(key)) != identity.normalized(scope.get(key))
                   for key in ("given_name", "family_name"))
            or has_qmb_raw or any(reported(row) for row in _stedi_entries(source))
            or not stedi_payers.active_part_b_271(source, day)
            or terms.get("service_date_matches") is False or terms.get("coverage_dates_invalid")
            or inquiry_date and (inquiry_date != day or terms.get("service_date_matches") is not True
                                 and not request_date_clearance)):
        return {"status": "unconfirmed"}
    collection_event("prebooking_medicare_protection", stage="financial_evidence", source="CMS HETS", outcome="not_qmb", count=1)
    return {"status": "not_qmb", "service_date": day, "reference": check_id,
            "evidence_ids": ["HETS:active_part_b:no_qmb_period"] +
                (["HETS:verified_original_request_date"] if request_date_clearance else []),
            "verified_at": datetime.now(timezone.utc).isoformat()}
