"""Interpret one unsaved Stedi check for a prospective clinic patient."""
from __future__ import annotations

import re

from app.insurance import commercial, cpt_policy, cpt_rules, identity, provider_specialty, visit_estimate


def cash_election(insurer: str, member: str, payer_id: str = "") -> bool:
    """Recognize an explicit self-pay selection in the existing insurer field."""
    return not member.strip() and not payer_id and insurer.strip().casefold() in {"self-pay", "self pay", "no insurance"}


def request_body(details: dict, payer: dict, provider: dict, *, service_type: str = "30",
                 service_date: str | None = None) -> dict:
    subscriber_first = details.get("subscriber_given_name") if details.get("relationship") == "dependent" else details["given_name"]
    subscriber_last = details.get("subscriber_family_name") if details.get("relationship") == "dependent" else details["family_name"]
    subscriber_birth = details.get("subscriber_birth_date") if details.get("relationship") == "dependent" else details["birth_date"]
    subscriber = {"dateOfBirth": subscriber_birth} if subscriber_birth else {}
    if subscriber_first and subscriber_last:
        subscriber["name"] = {"person": {"firstName": subscriber_first, "lastName": subscriber_last}}
        if suffix := details.get("subscriber_name_suffix"):
            subscriber["name"]["person"]["suffix"] = suffix
    body = {
        "payerId": payer["stediId"],
        "provider": {"npi": provider["npi"]},
        "subscriber": subscriber,
        "encounter": {"services": [{"system": "STC", "value": service_type}]},
    }
    if provider.get("tin"):
        body["provider"]["tin"] = provider["tin"]
    if provider.get("person_name"):
        body["provider"]["name"] = {"person": provider["person_name"]}
    elif provider.get("name"):
        body["provider"]["name"] = {"organization": provider["name"]}
    if details.get("member_id"):
        body["subscriber"]["memberId"] = details["member_id"]
    if details.get("relationship") == "dependent":
        body["dependent"] = {"name": {"person": {"firstName": details["given_name"],
                                                   "lastName": details["family_name"]}},
                             "dateOfBirth": details["birth_date"]}
    if service_date:
        body["encounter"]["dates"] = {"service": {"start": service_date}}
    if provider.get("prebooking_pos") in {"02", "10"} or provider.get("person_name") and provider.get("prebooking_pos") == "11":
        body["encounter"]["placeOfService"] = {"code": provider["prebooking_pos"]}
    return body


def visit_setting(reason: str) -> tuple[str | None, str | None]:
    if not visit_estimate.is_telehealth({"reason": reason}):
        return None, None
    home = bool(re.search(r"\b(?:at home|from home|home video|home telehealth)\b", reason, re.I))
    other = bool(re.search(r"\b(?:not at home|outside (?:the )?home|from (?:a|the) clinic)\b", reason, re.I))
    remote = "02" if other else "10" if home else None
    audio = bool(re.search(r"\b(?:phone only|audio[- ]only|telephone visit)\b", reason, re.I))
    video = bool(re.search(r"\b(?:video|audio[- ]video)\b", reason, re.I))
    modality = "audio_only" if audio and not video else "audio_video" if video and not audio else None
    return remote, modality


def plan_type(payload: dict) -> str | None:
    """Read one payer-reported active medical plan type, without guessing from benefit tiers."""
    from app.insurance.stedi_benefits.fields import _stedi_entries

    types = set()
    for row in _stedi_entries(payload):
        if (row.get("code") != "status" or "30" not in (row.get("serviceTypeCodes") or [])
                or str(row.get("status") or "").upper() not in {"ACTIVE", "ACTIVE_COVERAGE"}):
            continue
        words = set(re.findall(r"[A-Z0-9]+", str(row.get("insuranceType") or row.get("insuranceTypeCode") or "").upper()))
        found = words & {"PPO", "HMO", "EPO", "POS"} | {kind for kind, label in (("PPO", "PREFERRED PROVIDER ORGANIZATION"),
            ("HMO", "HEALTH MAINTENANCE ORGANIZATION"), ("EPO", "EXCLUSIVE PROVIDER ORGANIZATION"), ("POS", "POINT OF SERVICE")) if set(label.split()) <= words}
        types.update(found)
    if not types and (commercial.plan_details(payload) or {}).get("verified_card_network") == "BlueCard PPO":
        return "PPO"
    return next(iter(types)) if len(types) == 1 else None


def explicit_service_benefits(payload: dict, category: str, service_date: str,
                              lines: list[dict], provider: dict, context: dict | None) -> bool:
    """Reuse a completed office reply only when its selected specialist terms suffice."""
    from app.insurance.stedi_benefits.fields import _stedi_entries

    office = [line for line in lines if visit_estimate.service_type(line["code"], {}) == category]
    roles = provider.get("roles") or []
    role = provider_specialty.office_role(roles)
    if (category != "98" or len(office) != 1 or visit_estimate.clinical_group(office[0]["code"]) != "visit"
            or (context or {}).get("place_of_service") != "11"):
        return False
    from app.insurance import stedi_payers
    # HETS returns Part B plan-level financials on the general inquiry and
    # omits unannounced future-year financials. A dated, explicit Part B
    # office status establishes the service scope without another inquiry.
    if (stedi_payers.original_medicare_271(payload)
            and stedi_payers.active_part_b_271(payload, service_date, category)
            and confirmed_service_category(payload, category, service_date, lines, provider, context, explicit_date=True)):
        return True
    if role != "specialist":
        return False
    rows = [row for row in _stedi_entries(payload)
            if category in {str(code) for code in row.get("serviceTypeCodes") or []}]
    office_active = any(row.get("code") == "status" and str(row.get("status") or "").upper()
                        in {"ACTIVE", "ACTIVE_COVERAGE"} for row in rows)
    if not office_active and not payload.get("_prebooking_aetna_office_request_date"):
        return False
    if not any(row.get("code") in {"A", "B"} for row in rows):
        return False
    try:
        terms = commercial.normalize_stedi_271(payload, category, False,
            procedure_code=office[0]["code"], office_visit=True, service_date=service_date,
            place_of_service="11", provider_specialties=roles)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return False
    # A met individual medical maximum can coexist with a separate copay
    # maximum in the office response. Retrieve that scope before declaring
    # liability on household coverage with a positive family balance.
    if (terms.get("oop_remaining_cents") == 0 and (terms.get("family_oop_remaining_cents") or 0) > 0
            and not terms.get("separate_copay_limit")):
        return False
    selected = {terms.get("copay_id"), terms.get("coinsurance_id")}
    selected_rows = [row for row in rows if row.get("evidence_path") in selected]
    specialist_rows = len(selected) == len(selected_rows) == 2 and all(
        any("SPECIALIST" in str(note).upper() and "TELE" not in str(note).upper()
            for note in row.get("messages") or []) for row in selected_rows)
    from app.insurance import prebooking_aetna_snapshot
    snapshot = prebooking_aetna_snapshot.valid(payload, terms, service_date)
    return (terms.get("active") is True and (office_active or snapshot)
            and (terms.get("service_date_matches") is not False or snapshot)
            and not terms.get("coverage_dates_invalid") and not terms.get("coverage_status_conflict")
            and not terms.get("oop_remaining_conflict_ids") and not terms.get("oop_annual_conflict_ids")
            and not terms.get("source_errors") and type(terms.get("copay_cents")) is int
            and terms.get("coinsurance_percent") is not None and specialist_rows)


def confirmed_service_category(payload: dict, category: str, service_date: str,
                               lines: list[dict], provider: dict, context: dict | None,
                               *, explicit_date: bool = False) -> bool:
    """Evaluate an office response as the selected visit, not all STC 98 care."""
    office_code = next((str(line["code"]) for line in lines
        if category in {"98", "9"} and visit_estimate.clinical_group(line["code"]) == "visit"), None)
    terms = commercial.normalize_stedi_271(payload, category, False,
        service_date=service_date, procedure_code=office_code,
        office_visit=bool(office_code), office_service_types=["9"] if category == "9" else None,
        place_of_service=((context or {}).get("place_of_service") or "11") if office_code else None,
        provider_specialties=provider.get("roles") or [])
    period = terms.get("coverage_evidence") or {}
    # An exact dated request may be answered without a service-date echo.
    # Accept it only when the payer explicitly supplies a plan/eligibility
    # window through the date, including an active period that begins on the
    # requested date or remains open within the current benefit year. A prior
    # open-ended period alone cannot establish next-year coverage or balances.
    from app.insurance.prebooking_bootstrap import today
    period_covers_date = bool(period.get("start") and period["start"] <= service_date
                              and (period.get("end") and service_date <= period["end"]
                                   or not period.get("end") and (period["start"] == service_date
                                                                  or service_date[:4] == today()[:4])))
    from app.insurance import prebooking_aetna_snapshot
    snapshot = category in {"30", "98"} and prebooking_aetna_snapshot.valid(payload, terms, service_date)
    return (terms.get("active") is True and (terms.get("service_date_matches") is not False or snapshot)
            and (not explicit_date or terms.get("service_date_matches") is True or period_covers_date or snapshot))


def _person_matches(returned: dict, first: str, last: str, birth_date: str | None) -> bool:
    if not isinstance(returned, dict) or not isinstance(returned.get("name") or {}, dict):
        return False
    person = commercial.payer_person(returned)
    returned_first, returned_last = (identity.normalized(person.get("firstName")),
                                     identity.normalized(person.get("lastName")))
    return (bool(returned_first and returned_last)
            and returned_first == identity.normalized(first)
            and returned_last == identity.normalized(last)
            and (not birth_date or identity.birth_date(person.get("dateOfBirth")) == birth_date))


def _payer_name(person: dict) -> tuple[str, str] | None:
    returned = commercial.payer_person(person)
    first, last = returned.get("firstName"), returned.get("lastName")
    if all(isinstance(name, str) and 0 < len(name.strip()) <= 100
           and not any(ord(char) < 32 for char in name) for name in (first, last)):
        return first.strip(), last.strip()
    return None


def fill_payer_name(payload: dict, details: dict) -> dict:
    """Resolve one patient and subscriber from the returned member ID and birth date."""
    if (details.get("relationship") == "dependent" or payload.get("_prebooking_identity_conflict")
            or str(payload.get("status") or "").upper() in {"ERROR", "FAILED", "REJECTED"}
            or commercial.eligibility_errors(payload)):
        return details
    subscriber = payload.get("subscriber") if isinstance(payload.get("subscriber"), dict) else {}
    member = identity.normalized(details.get("member_id"))
    if not member or identity.normalized(subscriber.get("memberId")) != member:
        return details
    dependent = payload.get("dependent") if isinstance(payload.get("dependent"), dict) else None
    if payload.get("dependents"):
        return details
    people = [subscriber, dependent]
    declared_name = (details.get("given_name"), details.get("family_name"))
    matching = [
        person for person in people if isinstance(person, dict)
        and identity.birth_date(person.get("dateOfBirth")) == details["birth_date"]
        and (not person.get("memberId") or identity.normalized(person["memberId"]) == member)
        and (not all(declared_name) or _person_matches(person, *declared_name, details["birth_date"]))
    ]
    if len(matching) != 1:
        return details
    person = matching[0]
    name = _payer_name(person)
    if not name:
        return details
    if not dependent and person is subscriber:
        return {**details, "given_name": name[0], "family_name": name[1]}
    if person is not dependent or not (subscriber_name := _payer_name(subscriber)):
        return details
    return {**details, "given_name": name[0], "family_name": name[1], "relationship": "dependent",
            "subscriber_given_name": subscriber_name[0], "subscriber_family_name": subscriber_name[1],
            "subscriber_birth_date": identity.birth_date(subscriber.get("dateOfBirth"))}


def explain_missing_name(payload: dict, details: dict, outcome: str | None, coverage: dict) -> None:
    """Explain a member binding failure without requesting additional identity fields."""
    if details["given_name"] or details["family_name"]:
        return
    if outcome == "complete" and coverage["status"] == "needs_review":
        coverage["message"] = (
            "The insurer did not return one patient with the entered member ID and birth date. "
            "ClinicForce could not match the policy automatically.")
    elif (coverage["status"] == "payer_rejected"
          and {str(row.get(key) or "") for row in commercial.eligibility_errors(payload)
               for key in ("code", "errorCode", "industryCode")} & {"15", "33", "73", "75", "76"}):
        coverage["message"] += " ClinicForce could not match a single patient from the available sources."


def matches_identity(payload: dict, details: dict) -> bool:
    """Bind every paid response to the entered person and policy."""
    if payload.get("_prebooking_identity_conflict"):
        return False
    subscriber = payload.get("subscriber") if isinstance(payload.get("subscriber"), dict) else {}
    dependent = payload.get("dependent") if isinstance(payload.get("dependent"), dict) else {}
    person = dependent if dependent else subscriber
    matched = (_person_matches(person, details["given_name"], details["family_name"], details["birth_date"])
               and bool(identity.normalized(subscriber.get("memberId")))
               and (not details["member_id"] or identity.normalized(subscriber.get("memberId")) == identity.normalized(details["member_id"])))
    if details.get("relationship") == "dependent":
        matched = (matched and bool(dependent) and _person_matches(
            subscriber, details["subscriber_given_name"], details["subscriber_family_name"],
            details.get("subscriber_birth_date")))
    return matched


def patient_address(payload: dict, details: dict) -> dict | None:
    """Return only the payer address of the matched patient, never the policyholder's by default."""
    if not matches_identity(payload, details):
        return None
    person = payload.get("dependent") or payload.get("subscriber") or {}
    source = person.get("address") if isinstance(person, dict) else None
    if not isinstance(source, dict):
        return None
    fields = {"line1": "addressLine1", "line2": "addressLine2", "city": "city",
              "state": "state", "postal_code": "postalCode", "country": "country"}
    address = {}
    for target, key in fields.items():
        value = source.get(key)
        if isinstance(value, str) and value.strip() and not any(ord(char) < 32 for char in value):
            address[target] = value.strip()[:100]
    return address or None


def registration_details(payload: dict, details: dict) -> dict | None:
    """Expose only demographics attached to the identity-bound payer member."""
    if not matches_identity(payload, details):
        return None
    person = payload.get("dependent") or payload.get("subscriber") or {}
    if not isinstance(person, dict):
        return None
    gender = person.get("gender")
    contacts = person.get("contacts") if isinstance(person.get("contacts"), list) else []
    emails = [email for contact in contacts if isinstance(contact, dict)
              for email in (contact.get("emailAddresses") or [])
              if isinstance(email, str) and 3 <= len(email) <= 254
              and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)]
    dependent = payload.get("dependent") if isinstance(payload.get("dependent"), dict) else {}
    relation = (dependent.get("relationToSubscriber") or dependent.get("relationToSubscriberCode")
                or "Dependent") if dependent else "Self"
    return {"member_id": (payload.get("subscriber") or {}).get("memberId"),
            "gender": gender if isinstance(gender, str) and len(gender) <= 30 else None,
            "relationship": relation if isinstance(relation, str) and len(relation) <= 30 else "Dependent",
            "email": emails[0] if len(set(emails)) == 1 else None}


def evaluate(payload: dict, details: dict, service_date: str) -> dict:
    """Only a person-bound STC 30 response can establish current medical coverage."""
    result = {"status": "needs_review", "coverage_start": None, "coverage_end": None,
              "message": "The insurer did not return a clear coverage answer for this date."}
    errors = commercial.eligibility_errors(payload)
    if errors:
        codes = {str(row.get(key) or "").strip() for row in errors
                 for key in ("code", "errorCode", "industryCode")}
        messages = {
            "71": "The insurer rejected the birth date. Check the patient’s birth date and member ID.",
            "72": "The insurer rejected the member ID. Check the full ID and prefix on the insurance card, then try again.",
            "73": "The insurer rejected the subscriber name.",
            "75": "The insurer could not find the subscriber. Check the insurer and member ID on the current card.",
            "62": "The insurer could not check coverage for the requested service date. Try again closer to the visit.",
            "63": "The insurer could not check coverage for the requested service date. Try again closer to the visit.",
            "65": "The insurer could not match the patient to this policy. Check the member ID on the current card.",
            "67": "The insurer could not match the patient to this policy. Check the member ID on the current card.",
            "76": "The insurer could not match the patient to this policy. Check the member ID on the current card.",
            "42": "The insurer's eligibility service is temporarily unavailable. Try the inquiry again later.",
            "80": "The insurer's eligibility service is temporarily unavailable. Try the inquiry again later.",
            "41": "The payer reported an authorization or access restriction for the inquiry.",
            "43": "The payer could not identify the requesting provider.",
            "79": "The payer or clearinghouse could not identify a participant or route this eligibility request (AAA 79).",
        }
        result.update(status="payer_rejected", message=next(
            (messages[code] for code in ("71", "72", "73", "75", "62", "63", "65", "67", "76", "42", "80", "41", "43", "79") if code in codes),
            "The insurer rejected the submitted member details. Check the insurance card and try again."))
        return result
    if str(payload.get("status") or "").upper() in {"ERROR", "FAILED", "REJECTED"}:
        result.update(status="payer_rejected", message="The insurer rejected this inquiry. Check the card details and try again.")
        return result
    if not matches_identity(payload, details):
        result["message"] = "The insurer did not match this person and member ID. Check the member ID and insurer on the current card."
        return result
    try:
        benefits = commercial.normalize_stedi_271(payload, "30", False, service_date=service_date)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return result
    coverage = benefits.get("coverage_evidence") or {}
    result.update(coverage_start=coverage.get("start"), coverage_end=coverage.get("end"))
    from app.insurance import prebooking_aetna_snapshot
    if prebooking_aetna_snapshot.valid(payload, benefits, service_date):
        returned = benefits["returned_service_dates"]["start"]
        return {**result, "status": "active_today", "message": f"Aetna's {returned} benefits are a prior-date snapshot. The plan's reported effective period includes the requested visit; the clinic office copay advance remains provisional."}
    if (benefits.get("coverage_dates_invalid") or benefits.get("coverage_status_conflict")
            or benefits.get("service_date_matches") is False or benefits.get("source_errors")):
        return result
    if benefits.get("active") is True and coverage.get("status") == "ACTIVE":
        result.update(status="active_today", message="General medical coverage is active for the checked date.")
    elif benefits.get("active") is False and coverage.get("status") in {"INACTIVE", "EXPIRED", "FUTURE"}:
        result.update(status="inactive_today", message="The insurer reports no active general medical coverage for the checked date.")
    return result


def plan(reason: str, visit_type: str, suggestions: dict, policy: dict | None = None,
         *, scenario: dict | None = None) -> dict:
    """Pair optional AI ideas with one clearly labelled office-visit planning baseline."""
    groups = []
    seen = set()
    explicit_codes = cpt_rules.planned_cpt_codes(reason)
    named_codes = cpt_policy.mentioned_codes(reason) if policy is not None else set()
    outside_named_code = any(not cpt_policy.allowed(policy, code) for code in named_codes)
    ncs = cpt_rules.documented_ncs_code(reason)
    emg = explicit_codes & cpt_rules.EMG_ADD_ONS
    emg = emg if len(emg) == 1 else set()
    explicit_procedures = {code for code in explicit_codes if cpt_rules.service_definition(code)["group"] != "visit"
                           and cpt_policy.allowed(policy, code)}
    explicit_office = {code for code in explicit_codes if cpt_rules.service_definition(code)["group"] == "visit"
                       and cpt_policy.allowed(policy, code)}
    default_codes = explicit_procedures.copy()
    scenario_codes = {row['code']: row['units'] for row in (scenario or {}).get('codes', [])}
    if scenario and scenario['kind'] in {'unknown', 'emg_ncs'}:
        default_codes = set(scenario_codes)
        ncs = next((code for code in scenario_codes if code in cpt_rules.NCS_CODES), None)
        emg = {code for code in scenario_codes if code in cpt_rules.EMG_ADD_ONS}
    for group in (suggestions.get("groups") or [])[:8]:
        if not isinstance(group, dict):
            continue
        codes = []
        for candidate in (group.get("codes") or [])[:12]:
            code = str(candidate.get("code") or "").upper() if isinstance(candidate, dict) else ""
            if (not re.fullmatch(r"(?:\d{5}|[A-Z]\d{4}|\d{4}[A-Z])", code)
                    or code in seen or code == '99201' or not cpt_policy.allowed(policy, code)):
                continue
            if outside_named_code and code not in named_codes:
                continue  # An unsupported named procedure cannot justify unrelated AI alternatives.
            if code in cpt_rules.NCS_CODES and cpt_rules.documented_ncs_code(reason) != code:
                continue
            if cpt_rules.service_definition(code)["group"] == "visit":
                continue  # The planning visit has one explicit baseline, not an unchosen E/M family.
            seen.add(code)
            codes.append({"code": code, "label": str(candidate.get("description") or group.get("label") or "Possible service")[:160],
                          "reason": str(candidate.get("reason") or "Possible planned service")[:500],
                          "role": cpt_rules.service_definition(code)["role"],
                          "service_type": visit_estimate.service_type(code, {}),
                          "selected_by_default": code in default_codes,
                          "default_units": scenario_codes.get(code, 1)})
        if codes or group.get("description") or group.get("codes"):
            groups.append({"label": str(group.get("label") or "Possible services")[:120],
                           "description": str(group.get("description") or (
                               "Confirm the exact planned service details before pricing." if not codes else ""))[:500],
                           "selection_mode": "single" if group.get("selection_mode") == "single" else "multiple",
                           "codes": codes})
    if scenario and scenario['kind'] == 'emg_ncs':
        choices = sorted(code for code in cpt_rules.NCS_CODES if cpt_policy.allowed(policy, code))
        if choices:
            groups.append({"label": "Nerve-conduction study count", "description":
                           "One provisional level is selected. Adjust the study-count slider when the planned count is known.",
                           "selection_mode": "single", "codes": [{"code": code,
                           "label": f"NCS · {cpt_rules.NCS_STUDY_RANGES[code]} studies",
                           "reason": "One study-count level for the planned NCS service.",
                           "role": cpt_rules.service_definition(code)["role"], "service_type": "73",
                           "selected_by_default": code == ncs, "default_units": 1} for code in choices]})
    elif ncs and ncs not in seen and cpt_policy.allowed(policy, ncs):
        groups.append({"label": "Planned nerve-conduction service", "description":
                       "Confirm the planned study count and same-day needle work before estimating.",
                       "selection_mode": "single", "codes": [{"code": ncs, "label": "Nerve-conduction study",
                       "reason": "Explicit CPT or study count in the visit reason.",
                       "role": cpt_rules.service_definition(ncs)["role"], "service_type": "73",
                       "selected_by_default": ncs in default_codes,
                       "default_units": scenario_codes.get(ncs, 1)}]})
    for code in sorted(code for code in emg - seen if cpt_policy.allowed(policy, code)):
        groups.append({"label": "Planned needle EMG", "description":
                       "Confirm the same-day nerve-conduction service and planned muscles.",
                       "selection_mode": "multiple", "codes": [{"code": code, "label": "Needle EMG add-on",
                       "reason": "Explicit CPT in the visit reason.", "role": cpt_rules.service_definition(code)["role"],
                       "service_type": "73", "selected_by_default": code in default_codes,
                       "default_units": scenario_codes.get(code, 1)}]})
    if not scenario or scenario["kind"] == "other":
        other_explicit = explicit_procedures - seen - cpt_rules.NCS_CODES - cpt_rules.EMG_ADD_ONS
        for code in sorted(other_explicit):
            groups.append({"label": f"Planned procedure · {code}", "description": "Explicitly requested procedure.",
                           "selection_mode": "single", "codes": [{"code": code, "label": f"CPT {code}",
                           "reason": "Explicit CPT in the visit reason.", "role": cpt_rules.service_definition(code)["role"],
                           "service_type": visit_estimate.service_type(code, {}), "selected_by_default": True,
                           "default_units": 1}]})
    separate_office = cpt_rules.separate_office_requested(reason)
    include_office = bool(explicit_office or separate_office or
                          (not explicit_procedures and (not scenario or scenario["kind"] == "other"))
                          or scenario and scenario["kind"] == "emg_ncs" and scenario.get("separate_office"))
    if visit_type in {"new", "established"} and include_office:
        codes = ("99202", "99203", "99204", "99205") if visit_type == "new" else ("99213",)
        codes = tuple(code for code in codes if cpt_policy.allowed(policy, code))
        default_code = (policy.get('estimation_defaults') or {}).get('new_patient' if visit_type == 'new' else 'returning_patient') if policy else ("99204" if visit_type == "new" else "99213")
        if len(explicit_office) == 1 and next(iter(explicit_office)) in codes:
            default_code = next(iter(explicit_office))
        label = "new-patient" if visit_type == "new" else "returning-patient"
        if codes:
            groups.insert(0, {"label": "Office visit included in estimate",
                          "description": "This is a starting price scenario; the final billed level may differ.",
                          "selection_mode": "single", "codes": [{"code": code,
                                     "label": "Office visit",
                                     "reason": f"Planning baseline for a {label} office visit; the billed level can differ.",
                                     "role": "consultation", "service_type": "98",
                                     "selected_by_default": code == default_code,
                                     "default_units": 1} for code in codes]})
    return {"groups": groups, "notes": [str(note)[:500] for note in (suggestions.get("notes") or [])[:5]],
            "message": "ClinicForce selected a provisional EMG/NCS cost scenario; confirm any assumptions before final coding."
            if scenario and scenario['kind'] == 'emg_ncs' else
            "Describe the planned visit or testing before ClinicForce checks its price."
            if scenario and scenario['kind'] == 'unknown' else
            "The office visit and explicitly named EMG CPTs start in this planning scenario. Other services are optional ideas; final coding depends on care performed.",
            "planning": scenario or {"kind": "office", "source": "office_baseline", "question": "", "assumptions": []}}


class ServicePlanNeedsRebuild(ValueError):
    """The visit description can be used to rebuild an inconsistent selection."""


class ServiceUnitsNeedConfirmation(ValueError):
    """The submitted count is missing or outside the supported clinical scope."""


def validate_services(services: list[dict], visit_type: str, reason: str) -> list[dict]:
    if any(type(row.get("units")) is not int or not 1 <= row["units"] <= 4 for row in services):
        raise ServiceUnitsNeedConfirmation("Confirm the exact planned procedure and units. The selected procedure count must be between one and four.")
    codes = [row["code"] for row in services]
    if (visit_estimate.is_emg_visit({'reason': reason})
            and not set(codes) & cpt_rules.NCS_CODES):
        raise ServicePlanNeedsRebuild("The planned EMG/NCS service is missing its nerve-conduction level.")
    if len(set(codes)) != len(codes):
        raise ValueError("Choose each planned code only once.")
    if sum(cpt_rules.service_definition(code)["group"] == "visit" for code in codes) > 1:
        raise ValueError("Choose only one office visit level.")
    if visit_type == "new" and any(code in {str(n) for n in range(99212, 99216)} for code in codes):
        raise ServicePlanNeedsRebuild("Established-patient visit codes do not match a new patient.")
    if visit_type == "established" and any(code in {str(n) for n in range(99202, 99206)} for code in codes):
        raise ServicePlanNeedsRebuild("New-patient visit codes do not match an established patient.")
    issues = cpt_rules.service_selection_issues(codes)
    if issue := cpt_rules.dbs_plan_issue(codes, {"reason": reason}):
        issues.append(issue)
    if issues:
        raise ValueError(issues[0])
    return [{"id": f"prospective:{row['code']}", "code": row["code"], "units": row["units"],
             "modifiers": row.get("modifiers") or [], "source": "Prospective planning scenario", "confirmed": True}
            for row in services]


def provisional_scope(reason: str, source: str | None) -> bool:
    """The reason or planner declares an assumed electrodiagnostic scope."""
    from app.insurance import prebooking_emg_plan
    if source in {'bedrock_provisional', 'clinic_scenario'}:
        return True
    if not visit_estimate.is_emg_visit({'reason': reason}):
        return False
    explicit = cpt_rules.planned_cpt_codes(reason)
    return (not cpt_rules.documented_ncs_code(reason) or
            bool(re.search(r'\b(?:emg|electromyograph\w*|needle)\b', reason, re.I))
            and not explicit & cpt_rules.EMG_ADD_ONS
            and not prebooking_emg_plan.documented_needle_scope(reason))
