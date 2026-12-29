"""Resolve an exact patient and policy without using historical financial evidence."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
from dataclasses import dataclass
from time import monotonic

from botocore.exceptions import BotoCoreError, ClientError
from fastapi.concurrency import run_in_threadpool
from psycopg import Error as DatabaseError

from app.core import object_store, prebooking_identity_store as store
from app.insurance import (commercial, identity, network_participation, prebooking,
                           prebooking_271, prebooking_ecw, prebooking_requirements, stedi_payers)
from app.logs.collection_audit import collection_event


@dataclass(frozen=True)
class Resolution:
    outcome: str
    details: dict | None = None
    policy: dict | None = None
    dependencies: tuple[str, ...] = ()
    retained_payer_identity: bool = False


def _scope(practice_id: str) -> list[str]:
    if network_participation.is_nmct_practice(practice_id):
        return [network_participation.NMCT_PRACTICE_ID, network_participation.NMCT_REGISTERED_PRACTICE_ID]
    return [practice_id]


def _event(source: str, outcome: str, start: float, count: int = 0, *, reason: str | None = None) -> None:
    collection_event("prebooking_recovery_attempt", stage="identity", source=source, outcome=outcome,
                     reason_code=reason, count=count, duration_ms=round((monotonic() - start) * 1000))


def _person_key(details: dict) -> tuple[str, ...]:
    first, last = details["given_name"], details["family_name"]
    dependent = details.get("relationship") == "dependent"
    return tuple(map(identity.normalized, (first, last, "dependent" if dependent else "self",
        details.get("subscriber_given_name") if dependent else first,
        details.get("subscriber_family_name") if dependent else last)))


def registration_role_difference(payer_identity: dict, registration: dict) -> bool:
    """A bound chart can misclassify the subscriber relationship of the same patient."""
    payer_key, chart_key = _person_key(payer_identity), _person_key(registration)
    return payer_key[:2] == chart_key[:2] and payer_key[2] != chart_key[2]


def registration_mismatch(payer_identity: dict, registration: dict, details: dict) -> bool:
    """Only a bound chart can be superseded by a unique retained payer identity."""
    if (not registration.get('given_name') or not registration.get('family_name')
            or registration.get('multiple') or not registration.get('member_id')
            or identity.normalized(registration['member_id']) != identity.normalized(details.get('member_id'))
            or not details.get('birth_date') or identity.birth_date(registration.get('birth_date')) != details['birth_date']):
        return False
    registered = _person_key(registration)
    retained = _person_key(payer_identity)
    if not any(a and a == b for a, b in zip(retained[:2], registered[:2])):
        return False
    return retained != registered or bool(
        payer_identity.get('subscriber_birth_date') and registration.get('subscriber_birth_date')
        and payer_identity['subscriber_birth_date'] != registration['subscriber_birth_date'])


def _historical_candidate(row: dict, details: dict, payer: dict) -> tuple[dict | None, str]:
    try:
        if not row["object_key"] or not row["digest"] or not object_store.owns_staff_document(
                row["object_key"], row["practice_id"], row["id"]):
            return None, "object_scope_mismatch"
        payload = object_store.verified_json(row["object_key"], row["digest"])
        if payload is None:
            return None, "invalid_digest"
        if (payload.get("_ecw_response") or commercial.eligibility_errors(payload) or prebooking_271.rejection_rows(payload)
                or not (payload.get("plans") or payload.get("benefitsInformation")
                        or (stedi_payers.original_medicare_route(payer) and payload.get("x12")))
                or not prebooking_requirements.same_payer(payload, payer)):
            return None, "payer_evidence_mismatch"
        # Clear supplied names for the exact-match search so conflicts remain visible.
        inquiry = {"member_id": details["member_id"], "birth_date": details["birth_date"],
                   "given_name": "", "family_name": "", "relationship": "self"}
        if (raw_npis := prebooking_271.raw_provider_npis(payload)) and len(raw_npis) == 1:
            if (payload.get("provider") or {}).get("npi") not in (None, next(iter(raw_npis))):
                return None, "payer_evidence_mismatch"
            payload = prebooking_271.recover_self_subscriber(payload, inquiry, next(iter(raw_npis)))
            if payload.get("_prebooking_identity_conflict"):
                return None, "payer_evidence_mismatch"
        candidate = prebooking.fill_payer_name(payload, inquiry)
        if candidate["given_name"] and prebooking.matches_identity(payload, candidate):
            return {**candidate, **_subscriber_suffix(payload)}, "matched_raw_271" if payload.get("_prebooking_identity_source") == "raw_271" else "matched"
        if stedi_payers.original_medicare_route(payer):
            raw = prebooking_271.medicare_subscriber_identity(payload, candidate)
            if raw:
                return raw, "matched_raw_271"
    except ClientError as exc:
        error = exc.response.get("Error", {}).get("Code")
        if error in {"AccessDenied", "AccessDeniedException", "KMS.AccessDeniedException", "403"}:
            return None, "object_access_denied"
        if error in {"NoSuchKey", "NotFound", "404"}:
            return None, "object_not_found"
        return None, "source_unavailable"
    except (BotoCoreError, RuntimeError, ValueError, AttributeError, TypeError, KeyError):
        return None, "source_unavailable"
    return None, "no_exact_identity"


def _history(practices: list[str], details: dict, payer: dict) -> tuple[list[dict], bool]:
    member, dob = identity.normalized(details["member_id"]), details["birth_date"]
    rows = store.historical_responses(practices, member, dob)
    if len(rows) > store.MAX_CANDIDATES:
        return [], True
    candidates = []
    unavailable = False
    for row in rows:
        start = monotonic()
        found, status = _historical_candidate(row, details, payer)
        _event("retained_271", status, start, int(found is not None),
               reason=status if status in {"object_access_denied", "object_not_found", "invalid_digest",
                                            "object_scope_mismatch", "source_unavailable"} else None)
        if found:
            candidates.append({**found, "_retained_chart_id": row.get("chart"), "_retained_payer_label": row.get("payer_label")})
        unavailable |= status in {"source_unavailable", "object_access_denied", "object_not_found", "invalid_digest"}
    if not candidates and stedi_payers.original_medicare_route(payer):
        from app.insurance import prebooking_medicare_alias

        if prebooking_medicare_alias.names_needed(details):
            try:
                candidates.extend(prebooking_medicare_alias.retained_matches(practices, details))
            except (BotoCoreError, ClientError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
                unavailable = True
                _event("medicare_alias_retained", "unavailable", monotonic())
    if unavailable and not candidates:
        raise RuntimeError("The matching protected eligibility evidence could not be read.")
    return candidates, False


def _intake_names(practices: list[str], details: dict, payer: dict) -> list[dict]:
    member, dob = identity.normalized(details["member_id"]), details["birth_date"]
    rows = store.intake_candidates(practices, member, dob)
    if len(rows) > store.MAX_CANDIDATES:
        return []
    names = []
    for row in rows:
        fields = row["fields"]
        if not prebooking_ecw.matches_payer(fields.get("payer") or "", payer):
            continue
        first = row["given_name"] or fields.get("given_name")
        last = row["family_name"] or fields.get("family_name")
        if not (first and last) and fields.get("member_name"):
            first, _, last = fields["member_name"].strip().rpartition(" ")
        if all(isinstance(name, str) and 0 < len(name.strip()) <= 100
               and all(ord(char) >= 32 for char in name) for name in (first, last)):
            names.append({**details, "given_name": first.strip(), "family_name": last.strip()})
    return names


async def _read(label, source, *args):
    start = monotonic()
    try:
        return await asyncio.wait_for(run_in_threadpool(source, *args), 5)
    except asyncio.TimeoutError:
        reason = "identity_source_deadline"
    except DatabaseError as exc:
        if exc.sqlstate == "57014":
            reason = "identity_db_statement_timeout"
        elif exc.sqlstate == "42501":
            reason = "identity_db_access_denied"
        elif exc.sqlstate in {"42P01", "42703"}:
            reason = "identity_db_schema_missing"
        else:
            reason = "identity_db_unavailable"
    except (RuntimeError, ValueError):
        reason = "identity_source_unavailable"
    _event(label, "unavailable", start, reason=reason)
    return None

async def resolve(practice_id: str, details: dict, payer: dict, service_date: str) -> Resolution:
    member = identity.normalized(details.get("member_id"))
    if not member or not member.isascii() or not details.get("birth_date"):
        return Resolution("missing")
    start = monotonic()
    scope = _scope(practice_id)
    history, intakes, indexed = await asyncio.gather(
        _read("historical_eligibility", _history, scope, details, payer),
        _read("patient_intake_card", _intake_names, scope, details, payer),
        _read("identity_index", _recent, scope, details, payer))
    historical, limited = history or ([], False)
    if indexed is not None:
        limited |= len(indexed) > store.MAX_CANDIDATES
        historical = [*historical, *indexed[:store.MAX_CANDIDATES]]
    if history is not None:
        matches, limit_hit = history
        _event("historical_eligibility", "limited" if limit_hit else "matched" if matches else "missing",
               start, len(matches))
    if intakes is not None:
        _event("patient_intake_card", "found" if intakes else "missing", start, len(intakes))
    if indexed is not None:
        _event("identity_index", "found" if indexed else "missing", start, len(indexed))
    canonical = {}
    conflicts = set()
    for item in historical:
        key = _person_key(item)
        previous = canonical.get(key, {})
        before, after = previous.get("subscriber_birth_date"), item.get("subscriber_birth_date")
        if before and after and before != after:
            conflicts.add(key)
        before_suffix, after_suffix = previous.get("subscriber_name_suffix"), item.get("subscriber_name_suffix")
        if before_suffix and after_suffix and identity.normalized(before_suffix) != identity.normalized(after_suffix):
            conflicts.add(key)
        canonical[key] = {**previous, **{field: value for field, value in item.items() if value}}
    retained_key = next(iter(canonical)) if len(canonical) == 1 and not conflicts else None
    if retained_key:
        chart_ids = sorted({row["_retained_chart_id"] for row in historical
                            if row.get("_retained_chart_id") and _person_key(row) == retained_key})
        if chart_ids:
            canonical[retained_key]["_retained_chart_ids"] = chart_ids
        labels = sorted({row["_retained_payer_label"] for row in historical if row.get("_retained_payer_label")
                         and _person_key(row) == retained_key})
        if labels:
            canonical[retained_key]["_retained_payer_labels"] = labels
    demographics = {(identity.normalized(row["given_name"]), identity.normalized(row["family_name"])): row
                    for row in [*(intakes or []), *canonical.values()]}
    # An intake is a search hint. An exact chart, active member policy, and payer corroborate it.
    policies_by_person = {}
    verified = []
    if 0 < len(demographics) <= 3:
        start = monotonic()
        policies = await asyncio.gather(*(prebooking_ecw.corroborate(practice_id,
            {**row, "birth_date": details["birth_date"], "member_id": details["member_id"]}, payer, service_date)
            for row in demographics.values()))
        policies_by_person = dict(zip(demographics, policies))
        verified = [row for row in policies if row and row.get("member_id")]
        _event("ecw_policy", "matched" if verified else "missing", start, len(verified))
    changed_policy = None
    for policy in verified:
        key = _person_key(policy)
        if retained_key and registration_mismatch(canonical[retained_key], policy, details):
            changed_policy = policy
            continue
        if retained_key and registration_role_difference(canonical[retained_key], policy):
            _event("ecw_policy", "payer_relationship_preferred", start, reason="registration_relationship_differs")
            continue
        if key in canonical:
            historical_dob, ecw_dob = canonical[key].get("subscriber_birth_date"), policy.get("subscriber_birth_date")
            if historical_dob and ecw_dob and historical_dob != ecw_dob:
                conflicts.add(key)
        else:
            canonical[key] = policy
    if limited or len(canonical) > 1 or conflicts:
        _event("identity_resolution", "conflict", start, reason="identity_conflict")
        return Resolution("conflict")
    if not canonical:
        unavailable = any(source is None for source in (history, intakes, indexed))
        reason = "identity_source_unavailable" if unavailable else "identity_not_found"
        _event("identity_resolution", "unavailable" if unavailable else "missing", start, reason=reason)
        return Resolution("unavailable" if unavailable else "missing")
    key, enriched = next(iter(canonical.items()))
    policy = next((row for row in verified if _person_key(row) == key or
                   retained_key == key and registration_role_difference(enriched, row)), None)
    if not policy and changed_policy:
        policy = changed_policy
    if not policy and (policies_by_person.get(key[:2]) or {}).get("multiple"):
        policy = {"multiple": True}
    if policy and policy.get("given_name") and policy.get("family_name") and _person_key(policy) == key and not enriched.get("subscriber_birth_date"):
        enriched = {**enriched, "subscriber_birth_date": policy.get("subscriber_birth_date")}
    _event("identity_resolution", "matched", start, 1)
    verified = _projection(enriched)
    if retained_key == key:
        if changed_policy:
            verified['_fresh_payer_identity'] = True
        verified.update({field: enriched[field] for field in ("_retained_chart_ids", "_retained_payer_labels") if enriched.get(field)})
    return Resolution("matched", verified, policy, retained_payer_identity=retained_key == key)


def _projection(details: dict) -> dict:
    return {key: details[key] for key in ("given_name", "family_name", "relationship",
        "subscriber_given_name", "subscriber_family_name", "subscriber_birth_date", "subscriber_name_suffix")
            if key in details}


def _subscriber_suffix(payload: dict) -> dict:
    name = (payload.get("subscriber") or {}).get("name") or {}
    suffix = (name.get("person") or {}).get("suffix")
    if isinstance(suffix, str) and suffix.strip() and len(suffix) <= 15 and suffix.isascii() and suffix.isprintable():
        return {"subscriber_name_suffix": suffix.strip()}
    return {}


def _policy_key(secret: str, practice_id: str, details: dict, payer: dict) -> str:
    route = "CMS" if stedi_payers.original_medicare_route(payer) else payer["stediId"]
    return _token(secret, ["prebooking_identity", practice_id, route,
                           identity.normalized(details["member_id"]), details["birth_date"]])


def _token(secret: str, fields: list) -> str:
    return hmac.digest(secret.encode(), json.dumps(fields, separators=(",", ":")).encode(), "sha256").hex()


def _recent(scope: list[str], details: dict, payer: dict) -> list[dict]:
    secret = os.getenv("COMMERCIAL_EVIDENCE_HMAC_KEY", "").strip()
    if not secret:
        return []
    return store.recent_identities([(practice, _policy_key(secret, practice, details, payer)) for practice in scope])


def remember(practice_id: str, details: dict, payer: dict, payload: dict) -> None:
    secret = os.getenv("COMMERCIAL_EVIDENCE_HMAC_KEY", "").strip()
    if (not secret or not details.get("member_id") or commercial.eligibility_errors(payload)
            or not prebooking_requirements.same_payer(payload, payer)
            or not prebooking.matches_identity(payload, details)):
        return
    bound = prebooking.fill_payer_name(payload, {**details, "relationship": "self"})
    if not prebooking.matches_identity(payload, bound):
        return
    demographics = _projection({**bound, **_subscriber_suffix(payload)})
    key = _policy_key(secret, practice_id, details, payer)
    subject = _token(secret, [
        key, _person_key(demographics), demographics.get("subscriber_name_suffix"),
        demographics.get("subscriber_birth_date") if demographics.get("relationship") == "dependent" else None,
    ])
    store.remember_identity(practice_id, key, subject, demographics)


async def retain(practice_id: str, details: dict, payer: dict, payload: dict) -> None:
    try:
        await asyncio.wait_for(run_in_threadpool(remember, practice_id, details, payer, payload), 2)
    except (asyncio.TimeoutError, DatabaseError, RuntimeError, ValueError):
        collection_event("prebooking_recovery_attempt", stage="identity", source="identity_index",
                         outcome="write_unavailable")
