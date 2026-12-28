"""Resolve prospective policies from linked or exact eCW charts."""

from __future__ import annotations

import asyncio
import re

import httpx
from psycopg import Error as DatabaseError
from fastapi.concurrency import run_in_threadpool

from app.core import staff_store
from app.insurance import cpt_rules, ecw_backend, identity, network_participation, stedi_payers
from app.insurance.ecw.ecw_coverage import coverage_member_id, coverage_subscriber
from app.insurance.ecw.ecw_coverage_fields import _relationship
from app.insurance.ecw.ecw_fields import _coding, _display, _name, _period_contains, _reference
from app.logs.collection_audit import collection_event


def _linked_patient(practice_id: str, details: dict, portal_patient_id: str | None, include_local: bool = False) -> dict | None:
    if not portal_patient_id and details.get("given_name") and details.get("family_name"):
        matches = staff_store.find_patients(practice_id, "", details["given_name"], details["family_name"],
                                            details["birth_date"])
        if len(matches) == 1 and matches[0].get("identity_status") == "confirmed":
            return matches[0]
        return None

    member = identity.normalized(details.get("member_id"))
    if portal_patient_id:
        identity_condition = "i.source = 'patient_upload' AND i.source_portal_patient_id = %s " \
            "AND lower(p.given_name) = lower(%s) AND lower(p.family_name) = lower(%s)"
        params = (portal_patient_id, details["given_name"], details["family_name"])
    elif member and member.isascii():
        identity_condition = "regexp_replace(lower(i.fields->>'member_id'), '[^a-z0-9]', '', 'g') = %s"
        params = (member,)
    else:
        return None
    ecw_condition = "" if include_local else "AND p.ecw_patient_id IS NOT NULL"
    with staff_store._connection() as connection:
        rows = connection.execute(f"""SELECT DISTINCT p.id, p.ecw_patient_id, p.given_name, p.family_name, p.birth_date
            FROM staff_patients p JOIN staff_intakes i ON i.practice_id = p.practice_id
                AND p.id = COALESCE(i.patient_id, i.expected_patient_id, i.auto_patient_id)
            WHERE p.practice_id = %s AND p.birth_date = %s AND p.identity_status = 'confirmed'
                {ecw_condition} AND {identity_condition}
            LIMIT 2""", (practice_id, details["birth_date"], *params)).fetchall()
    return rows[0] if len(rows) == 1 else None


async def policy(practice_id: str, details: dict, service_date: str,
                 *, portal_patient_id: str | None = None) -> dict | None:
    if not details.get("birth_date"):
        return None
    if not ecw_backend.configured():
        _source_unavailable("linked_policy", "ecw_not_configured")
        return None
    try:
        linked = await run_in_threadpool(_linked_patient, practice_id, details, portal_patient_id)
        if not linked or not linked.get("ecw_patient_id"):
            return None
        verified = {**details, "given_name": linked["given_name"], "family_name": linked["family_name"]}
        return await asyncio.wait_for(_policy(linked["ecw_patient_id"], verified, service_date), 6)
    except DatabaseError:
        _source_unavailable("linked_policy", "identity_db_unavailable")
        return None
    except (asyncio.TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError, ValueError, TypeError) as exc:
        _source_unavailable("linked_policy", "ecw_deadline" if isinstance(exc, asyncio.TimeoutError) else "ecw_source_unavailable")
        return None


def _source_unavailable(source: str, reason: str) -> None:
    collection_event("prebooking_recovery_attempt", stage="identity", source=source,
                     outcome="unavailable", reason_code=reason)


async def _policy(patient_id: str, details: dict, service_date: str, payer: dict | None = None) -> dict | None:
    client_id, issuer = ecw_backend.settings()
    reference = f"Patient/{patient_id}"
    async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
        token = await ecw_backend._access_token(client, client_id, issuer, ecw_backend.SCOPES)
        patient = await ecw_backend._read(client, issuer, token, reference)
        first, last = _name(patient)
        if (patient.get("id") != patient_id or patient.get("birthDate") != details["birth_date"]
                or identity.normalized(first) != identity.normalized(details["given_name"])
                or identity.normalized(last) != identity.normalized(details["family_name"])):
            return None
        return await _coverage(client, issuer, token, patient, details, service_date, payer)


async def corroborate(practice_id: str, details: dict, payer: dict, service_date: str) -> dict | None:
    # The backend token is for the configured NMCT issuer. Unlinked searches are only authorized there.
    if not network_participation.is_nmct_practice(practice_id):
        return None
    if not ecw_backend.configured():
        _source_unavailable("ecw_policy", "ecw_not_configured")
        return None
    if details.get("_retained_payer_labels"):
        payer = {**payer, "names": list(dict.fromkeys([*(payer.get("names") or []), *details["_retained_payer_labels"]]))}
    policy = None
    try:
        policy = await asyncio.wait_for(_demographic_policy(details, payer, service_date), 6)
        if policy and policy.get("member_id"):
            return policy
    except (asyncio.TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError, ValueError, TypeError) as exc:
        _source_unavailable("ecw_policy", "ecw_deadline" if isinstance(exc, asyncio.TimeoutError) else "ecw_source_unavailable")
    if details.get("member_id"):
        return await _bound_chart_policy(practice_id, details, details, payer, service_date) or policy
    return policy


async def _bound_chart_policy(practice_id: str, locator: dict, details: dict, payer: dict, day: str) -> dict | None:
    from app.core import prebooking_identity_store
    from app.insurance.prebooking_identity import _scope
    try:
        charts = locator.get("_retained_chart_ids") or await run_in_threadpool(
            prebooking_identity_store.chart_candidates, _scope(practice_id), locator["member_id"], locator["birth_date"], 5)
        if len(charts) > 4:
            _source_unavailable("bound_chart_policy", "clinic_chart_lookup_limited")
            return {"multiple": True}
        results = await asyncio.wait_for(asyncio.gather(*(_policy(chart, details, day, payer) for chart in charts)), 15)
        matches = [result for result in results if result and result.get("member_id")]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return {"multiple": True}
    except (DatabaseError, asyncio.TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError, ValueError, TypeError):
        _source_unavailable("bound_chart_policy", "ecw_source_unavailable")
    return None


async def replacement_policy(practice_id: str, details: dict, payer: dict, day: str) -> dict | None:
    """Locate a current policy after the old member's retained identity is verified."""
    if not network_participation.is_nmct_practice(practice_id) or not ecw_backend.configured():
        return None
    candidate = {**details, "member_id": ""}
    return await _bound_chart_policy(practice_id, details, candidate, payer, day) or await corroborate(practice_id, candidate, payer, day)


def update_policy_multiplicity(details: dict, policy: dict) -> bool:
    """Refresh the chart's coordination flag only with current bound coverage."""
    previous = bool(details.get("ecw_multiple_policies"))
    previous_policy = details.get("_prebooking_ecw_policy")
    if policy:
        if ((policy.get("source") or {}).get("coverage_id") and policy.get("service_date")
                and policy.get("member_id")
                and identity.normalized(policy["member_id"]) == identity.normalized(details.get("member_id"))):
            details["_prebooking_ecw_policy"] = policy
        else:
            details.pop("_prebooking_ecw_policy", None)
    if policy.get("multiple") or policy.get("other_policies"):
        details["ecw_multiple_policies"] = details["deposit_protected"] = True
    elif (policy.get("source") and policy.get("multiple") is False and policy.get("member_id")
          and identity.normalized(policy["member_id"]) == identity.normalized(details.get("member_id"))):
        details["ecw_multiple_policies"] = details["deposit_protected"] = False
    return (previous != bool(details.get("ecw_multiple_policies"))
            or previous_policy != details.get("_prebooking_ecw_policy"))


async def _demographic_policy(details: dict, payer: dict, service_date: str) -> dict | None:
    client_id, issuer = ecw_backend.settings()
    async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
        token = await ecw_backend._access_token(client, client_id, issuer, ecw_backend.SCOPES)
        params = {"given": details["given_name"], "family": details["family_name"],
                  "birthdate": details["birth_date"]}
        patient = await _exact_demographic_patient(client, issuer, token, params)
        if not patient:
            return None
        return await _coverage(client, issuer, token, patient, details, service_date, payer)


async def _exact_demographic_patient(client, issuer, token, params):
    matches = await ecw_backend._search(client, issuer, token, "Patient", params)
    expected = tuple(map(identity.normalized, (params["given"], params["family"])))
    exact = {row["id"]: row for row in matches if row.get("id") and row.get("active") is not False
             and row.get("birthDate") == params["birthdate"]
             and tuple(map(identity.normalized, _name(row))) == expected}
    return next(iter(exact.values())) if len(exact) == 1 else None


def matches_payer(name: str, payer: dict) -> bool:
    if (stedi_payers.generic_ecw_name_matches(name, payer)
            or any(stedi_payers._same_name(name, candidate, payer.get("operatingStates") or [])
                   for candidate in [payer.get("displayName") or "", *(payer.get("names") or [])]
                   if isinstance(candidate, str))):
        return True
    return stedi_payers.original_medicare_route(payer) and identity.normalized(name) in {
        "cms", "medicare", "medicarepartb", "originalmedicare", "medicareoftexas", "medicareoftexaspartb",
        "medicaretexas", "medicaretx", "nationalcentersformedicaremedicaidservices",
    }


async def _coverage(client, issuer, token, patient, details, service_date, payer=None) -> dict | None:
    patient_id = patient["id"]
    reference = f"Patient/{patient_id}"
    rows = await ecw_backend._search(client, issuer, token, "Coverage", {"patient": patient_id})
    active = [row for row in rows if _reference(row.get("beneficiary")) == reference
              and row.get("status") == "active" and _period_contains(row, service_date)]
    member = identity.normalized(details.get("member_id"))
    matches = [row for row in active if not member or identity.normalized(coverage_member_id(row)) == member]
    exact = []
    for row in matches:
        answer = await _coverage_record(client, issuer, token, patient, details, row)
        if answer:
            exact.append((row, answer))
    if len(exact) > 1:
        # eCW may list the same self-subscriber policy twice with different
        # registration order or references. Coalesce only fully agreeing
        # policy fields and a uniquely identified primary chart record. Do this
        # before route filtering so an unmatched insurer cannot create a second policy.
        primary = [item for item in exact if item[0].get("order") == 1]
        duplicates = [item[0] for item in exact if len(primary) == 1 and item is not primary[0]
                      and _duplicate_coverage(primary[0], item, patient)]
        if duplicates:
            active = [row for row in active if row not in duplicates]
            exact = [item for item in exact if item[0] not in duplicates]
            collection_event("prebooking_recovery_attempt", stage="identity", source="ecw_policy",
                             outcome="duplicate_registration_reconciled", count=len(duplicates))
    if payer:
        exact = [item for item in exact if matches_payer(item[1].get("insurer_text") or "", payer)]
    # Only the inactive-policy recovery path may select the clearly ordered
    # primary from a fully matched chart. Keep every other policy for COB.
    if (len(exact) > 1 and not member and not payer and details.get("_replace_inactive_policy")
            and len(exact) == len(active)):
        orders = [answer.get("order") for _, answer in exact]
        if (all(type(order) is int and order > 0 for order in orders)
                and len(set(orders)) == len(orders) and min(orders) == 1):
            exact = [item for item in exact if item[1]["order"] == 1]
    if len(exact) != 1:
        return {"multiple": True} if len(active) > 1 else None
    coverage, answer = exact[0]
    answer.update(active_count=len(active), service_date=service_date, multiple=len(active) > 1)
    # Retain exact candidates only from the same verified chart and visit date.
    if len(active) > 1:
        others = []
        for row in active:
            if row is not coverage:
                secondary = await _coverage_record(client, issuer, token, patient, details, row)
                if secondary:
                    others.append(secondary)
        if others:
            answer["other_policies"] = others
    return answer


def _duplicate_coverage(left: tuple, right: tuple, patient: dict) -> bool:
    left_row, first = left
    right_row, second = right
    if left_row is right_row:
        return True
    if any(left_row.get(key) != right_row.get(key) for key in ("payor", "period", "type", "class", "relationship")):
        return False
    if (first.get("relationship") != "self" or second.get("relationship") != "self"
            or not first.get("member_id") or not first.get("insurer_text")
            or any(identity.normalized(first.get(key)) != identity.normalized(second.get(key))
                   for key in ("member_id", "insurer_text", "subscriber_given_name", "subscriber_family_name"))):
        return False
    first_name, last_name = map(identity.normalized, _name(patient))
    if (not first_name or not last_name or not patient.get("birthDate")
            or identity.normalized(first.get("subscriber_given_name")) != first_name
            or identity.normalized(first.get("subscriber_family_name")) != last_name):
        return False
    dates = {record.get("subscriber_birth_date") for record in (first, second) if record.get("subscriber_birth_date")}
    return dates == {patient["birthDate"]}


async def _coverage_record(client, issuer, token, patient, details, coverage, payer=None) -> dict | None:
    patient_id = patient["id"]
    reference = f"Patient/{patient_id}"
    subscriber_ref = _reference(coverage.get("subscriber")) or ""
    resolved = {}
    if subscriber_ref.startswith(("Patient/", "RelatedPerson/")) and subscriber_ref != reference:
        resolved[subscriber_ref] = await ecw_backend._read(client, issuer, token, subscriber_ref)
    subscriber = coverage_subscriber(coverage, patient, resolved)
    payors = coverage.get("payor") or []
    payor = payors[0] if len(payors) == 1 else {}
    payer_ref = _reference(payor) or ""
    payer_name = payor.get("display")
    if not payer_name and payer_ref.startswith("Organization/"):
        payer_name = _display(await ecw_backend._read(client, issuer, token, payer_ref))
    first, last = _name(subscriber)
    relation = _relationship(coverage)
    member_id = coverage_member_id(coverage)
    if not (relation and member_id and first and last) or payer and not matches_payer(payer_name or "", payer):
        return None
    plan_classes = [{"type": str(coding.get("code")).casefold(), "value": item.get("value"), "name": item.get("name")}
                    for item in coverage.get("class") or [] if isinstance(item, dict)
                    for coding in (item.get("type") or {}).get("coding") or []
                    if isinstance(coding, dict) and coding.get("code")]
    answer = {"member_id": member_id, "insurer_text": payer_name,
              "plan_classes": plan_classes,
              "given_name": details["given_name"], "family_name": details["family_name"],
              "relationship": "self" if relation == "18" else "dependent",
              "subscriber_given_name": first, "subscriber_family_name": last,
              "subscriber_birth_date": subscriber.get("birthDate"),
              "order": coverage.get("order"),
              "source": {"_patient_id": patient_id, "coverage_id": coverage.get("id")}}
    return answer


async def saved_coverage(policy: dict, payer: dict, service_date: str) -> dict:
    if not matches_payer(policy.get("insurer_text") or "", payer):
        return {}
    try:
        return await asyncio.wait_for(ecw_backend.fetch_saved_eligibility(policy["source"], service_date), 5)
    except (asyncio.TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError, ValueError, TypeError):
        return {}


async def planned_study(practice_id: str, details: dict, service_date: str, *,
                        ecw_patient_id: str | None = None, allow_clinic_lookup: bool = True,
                        verified_identity: bool = False) -> list[dict]:
    """Recover exact dated orders from an already linked patient when the requested scope is unclear."""
    if not ecw_backend.configured():
        return []
    try:
        patient_id = ecw_patient_id
        if not patient_id and allow_clinic_lookup:
            linked = await run_in_threadpool(_linked_patient, practice_id, details, None)
            patient_id = (linked or {}).get("ecw_patient_id")
        if not patient_id and not (verified_identity and allow_clinic_lookup):
            return []
        client_id, issuer = ecw_backend.settings()
        async with httpx.AsyncClient(timeout=4, follow_redirects=False) as client:
            token = await asyncio.wait_for(ecw_backend._access_token(client, client_id, issuer, ecw_backend.SCOPES), 4)
            if not patient_id:
                params = {"given": details["given_name"], "family": details["family_name"], "birthdate": details["birth_date"]}
                patient = await asyncio.wait_for(_exact_demographic_patient(client, issuer, token, params), 4)
                if not patient:
                    return []
                patient_id = patient["id"]
            rows, timed_out, unavailable = await asyncio.wait_for(ecw_backend._optional_search(
                client, issuer, token, "ServiceRequest", {"patient": patient_id}), 4)
            if timed_out or unavailable:
                return []
            collection_event("prebooking_recovery_attempt", stage="clinical_scope", source="read_ecw_orders",
                             outcome="orders_returned" if rows else "no_orders", count=len(rows))
    except (asyncio.TimeoutError, ecw_backend.EcwBackendError, httpx.HTTPError, ValueError, TypeError):
        return []
    candidates = set()
    for row in rows:
        if (row.get("status") != "active" or row.get("intent") != "order"
                or _reference(row.get("subject")) != f"Patient/{patient_id}"
                or str(row.get("occurrenceDateTime") or "")[:10] != service_date):
            continue
        codes = set(_coding(row.get("code"), "procedure"))
        if len(codes) == 1 and codes <= cpt_rules.NCS_CODES | cpt_rules.EMG_ADD_ONS:
            candidates.update(codes)
    if len(candidates & cpt_rules.NCS_CODES) != 1 or len(candidates & cpt_rules.EMG_ADD_ONS) > 1:
        return []
    if not candidates & cpt_rules.EMG_ADD_ONS and re.search(r"\b(?:EMG|needle|electromyograph\w*)\b", details.get("reason", ""), re.I):
        return []
    return [{"code": code, "units": 1} for code in sorted(candidates)]


async def established_office(evidence: dict, provider_npi: str, service_date: str) -> bool | None:
    """Find a completed office E/M with the exact rendering provider within three years."""
    from datetime import date
    import re

    from app.insurance.ecw.ecw_appointment_fields import _history_summary
    from app.insurance.ecw.ecw_fields import _npi

    chart = evidence.get("_patient_id")
    if not chart or not provider_npi or not ecw_backend.configured():
        return None
    day = date.fromisoformat(service_date)
    try:
        try:
            earliest = day.replace(year=day.year - 3)
        except ValueError:
            earliest = day.replace(year=day.year - 3, day=28)
        client_id, issuer = ecw_backend.settings()
        async with httpx.AsyncClient(timeout=3, follow_redirects=False) as client:
            token = await ecw_backend._access_token(client, client_id, issuer, ecw_backend.SCOPES)
            rows, timed_out = await ecw_backend._bounded_search(client, issuer, token, "Encounter",
                [("patient", chart), ("date", f"ge{earliest.isoformat()}"), ("date", f"lt{service_date}")],
                timeout_seconds=3)
            if timed_out:
                return None
            practitioners = set()
            for visit in rows[:20]:
                if (_reference(visit.get("subject")) != f"Patient/{chart}"
                        or visit.get("status") not in {"finished", "completed"}):
                    continue
                history = _history_summary(visit, [], [])
                if not earliest.isoformat() <= str(history["date"] or "") < service_date:
                    continue
                if not any(re.fullmatch(r"992(?:0[2-5]|1[2-5])", code) for code in history["coded_services"]):
                    continue
                refs = {_reference(participant.get("individual")) for participant in visit.get("participant") or []
                        if isinstance(participant, dict)}
                refs = {ref for ref in refs if re.fullmatch(r"Practitioner/[A-Za-z0-9.-]{1,100}", ref or "")}
                if len(refs) == 1:
                    practitioners.update(refs)
            for ref in sorted(practitioners)[:3]:
                practitioner = await ecw_backend._read(client, issuer, token, ref)
                if (practitioner.get("resourceType") == "Practitioner"
                        and ref == f"Practitioner/{practitioner.get('id')}" and _npi(practitioner) == provider_npi):
                    return True
    except (asyncio.TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError, ValueError, TypeError):
        return None
    return False


async def completed_procedure_history(evidence: dict, service_date: str) -> list[dict]:
    """Read only completed, patient-bound encounter codes for a repeat clinical procedure."""
    from datetime import date, timedelta
    from app.insurance.ecw.ecw_appointment_fields import _history_summary

    chart = evidence.get("_patient_id")
    if not chart or not ecw_backend.configured():
        return []
    earliest = (date.fromisoformat(service_date) - timedelta(days=365)).isoformat()
    try:
        client_id, issuer = ecw_backend.settings()
        async with httpx.AsyncClient(timeout=4, follow_redirects=False) as client:
            token = await asyncio.wait_for(ecw_backend._access_token(client, client_id, issuer, ecw_backend.SCOPES), 4)
            visits, timed_out = await ecw_backend._bounded_search(client, issuer, token, "Encounter",
                [("patient", chart), ("date", f"ge{earliest}"), ("date", f"lt{service_date}")], timeout_seconds=4)
            if timed_out:
                return []
            procedures, timed_out = await ecw_backend._bounded_search(client, issuer, token, "Procedure",
                [("patient", chart), ("date", f"ge{earliest}"), ("date", f"lt{service_date}")], timeout_seconds=4)
            if timed_out:
                procedures = []
        bound = [row for row in procedures if row.get("status") == "completed"
                 and _reference(row.get("subject")) == f"Patient/{chart}"]
        history = [_history_summary(visit, bound, []) for visit in visits[:20]
                   if _reference(visit.get("subject")) == f"Patient/{chart}"
                   and visit.get("status") in {"finished", "completed"}]
        return sorted((row for row in history if earliest <= str(row.get("date") or "") < service_date
                       and row.get("coded_services")), key=lambda row: row["date"], reverse=True)[:10]
    except (asyncio.TimeoutError, httpx.HTTPError, ecw_backend.EcwBackendError, ValueError, TypeError):
        return []
