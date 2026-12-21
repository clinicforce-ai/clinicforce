"""Recover omitted financial rows from the X12 attached to the same Stedi reply."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from app.insurance import identity
from app.insurance.stedi_benefits.diagnosis import qualifiers
from app.insurance.stedi_benefits.fields import _benefit_notes, _network_indicator, _procedure, _stedi_cents, _stedi_entries

_FINANCIAL = {"A", "B", "C", "D", "G"}
_COVERAGE = {"1": "ACTIVE_COVERAGE", "6": "INACTIVE"}
_DATES = {"472": "service", "291": "plan", "307": "eligibility",
          "290": "coordinationOfBenefits", "346": "planBegin", "347": "planEnd", "348": "benefitBegin", "349": "benefitEnd"}
_PERIOD = {"7": "DAY", "22": "SERVICE_YEAR", "23": "CALENDAR_YEAR", "24": "YEAR_TO_DATE",
           "26": "EPISODE", "27": "VISIT", "29": "REMAINING"}


def _segments(raw: object) -> tuple[list[list[str]], str, str]:
    if not isinstance(raw, str) or len(raw) > 500_000:
        return [], "", ""
    raw = raw.strip()
    if raw.startswith("ISA") and len(raw) > 106:
        separator, component, repeat, end = raw[3], raw[104], raw[82], raw[105]
    else:
        separator, component, repeat, end = "*", ":", "^", "~"
    if len({separator, component, repeat, end}) != 4:
        return [], "", ""
    return [line.strip().split(separator) for line in raw.split(end) if line.strip()], component, repeat


def raw_provider_npis(payload: dict) -> set[str]:
    """Read only the explicitly identified information receiver in a 271."""
    segments, _, _ = _segments(payload.get("x12"))
    if [segment[:2] for segment in segments if segment[0] == "ST"] != [["ST", "271"]]:
        return set()
    loop = ""
    providers = set()
    for row in segments:
        if row[0] == "HL" and len(row) > 3:
            loop = row[3]
        elif loop == "21" and row[:2] == ["NM1", "1P"] and len(row) > 9 and row[8] == "XX":
            providers.add(row[9])
    return providers


def rejection_rows(payload: dict) -> list[dict]:
    """Preserve raw AAA location and permitted follow-up when JSON omitted it."""
    segments, _, _ = _segments(payload.get("x12"))
    if [segment[:2] for segment in segments if segment[0] == "ST"] != [["ST", "271"]]:
        return []
    locations = {"20": "PAYER", "21": "PROVIDER", "22": "SUBSCRIBER", "23": "DEPENDENT"}
    location = "ENVELOPE"
    rows = []
    for segment in segments:
        if segment[0] == "HL" and len(segment) > 3:
            location = locations.get(segment[3], "UNKNOWN")
        elif segment[0] == "EB" and location in {"SUBSCRIBER", "DEPENDENT"}:
            location += "_BENEFITS"
        elif (segment[0] == "AAA" and len(segment) > 4 and segment[1] == "N"
                and re.fullmatch(r"[A-Z0-9]{2}", segment[3])):
            rows.append({"code": segment[3], "location": location, "followupAction": segment[4]})
    return rows


def _related_entity_metadata(segments: list[list[str]], start: int) -> bool:
    """Recognize only a bounded 2120 benefit-related entity metadata loop."""
    entity = False
    for segment in segments[start + 1:]:
        if segment[0] == 'LE':
            return entity and segment[1:] == ['2120']
        if segment[0] == 'NM1':
            if entity or len(segment) < 3 or segment[1] in {'IL', '03'}:
                return False
            entity = True
        elif not entity or segment[0] not in {'N3', 'N4', 'PER', 'PRV'}:
            return False
    return False


def _raw_rows(payload: dict, details: dict, provider_npi: str, *, variable_ranges: bool = False) -> list[dict]:
    segments, component, repeat = _segments(payload.get("x12"))
    if [segment[:2] for segment in segments if segment[0] == "ST"] != [["ST", "271"]]:
        return []
    candidate: list[dict] = []
    matched_patient = False
    matched_provider = False
    matched_payer = False
    members: dict[str, tuple[str, str, str]] = {}
    expected_loop = "23" if payload.get("dependent") else "22"
    loop, patient_dob, rejected = "", "", False
    row = None
    visit_dates: dict = {}
    began_benefits = False
    for index, segment in enumerate(segments):
        tag, *fields = segment
        fields += [""] * max(0, 13 - len(fields))
        if tag == "HL":
            loop = fields[2]
            row = None
            began_benefits = False
        elif tag == "AAA":
            rejected = True
        elif tag == "NM1" and fields[0] == "PR" and loop == "20":
            payer = payload.get("payer") or {}
            from app.insurance.prebooking_requirements import bound_route_ids
            identifiers = {identity.normalized(payer.get("identification")), identity.normalized(payload.get("payerId"))}
            matched_payer = bool(fields[8]) and identity.normalized(fields[8]) in identifiers | bound_route_ids(payload)
        elif tag == "NM1" and fields[0] == "1P" and loop == "21":
            matched_provider = fields[7] == "XX" and fields[8] == provider_npi
        elif tag == "NM1" and loop in {"22", "23"} and fields[0] in {"IL", "03"}:
            if loop in members:
                return []
            members[loop] = fields[3], fields[2], fields[8]
        elif tag == "DMG" and loop == expected_loop and fields[0] == "D8":
            patient_dob = fields[1]
        elif tag == "DTP" and loop == expected_loop and (not began_benefits or row is not None):
            key = _DATES.get(fields[0])
            if not key:
                if row is not None:
                    candidate.pop()
                    row = None
                continue
            try:
                raw_dates = fields[2].split("-")
                dates = [date.fromisoformat(f"{part[:4]}-{part[4:6]}-{part[6:]}").isoformat()
                         for part in raw_dates if re.fullmatch(r"\d{8}", part)]
                if (len(dates) != len(raw_dates) or fields[1] != ("D8" if len(dates) == 1 else "RD8")
                        or len(dates) not in {1, 2} or dates[0] > dates[-1]):
                    return []
            except ValueError:
                return []
            if key in {"service", "eligibility", "plan"} and len(dates) == 1 and key != "service":
                # A single unqualified plan/eligibility date has no known start or end meaning.
                continue
            scope = row.setdefault("dates", {}) if row is not None else visit_dates
            value = {"start": dates[0], "end": dates[-1]} if len(dates) == 2 or key in {"service", "coordinationOfBenefits"} else dates[0]
            if key in scope and scope[key] != value:
                return []
            scope[key] = value
        elif tag == "EB":
            began_benefits = True
            row = None
            if loop == expected_loop and fields[0] == "R" and fields[3] == "QM":
                row = {"code": "R", "insuranceTypeCode": "QM", "serviceTypeCodes": [],
                       "evidence_path": f"x12:EB:{index}"}
                candidate.append(row)
                continue
            if loop != expected_loop or fields[0] not in _FINANCIAL | _COVERAGE.keys():
                continue
            if fields[0] in _COVERAGE:
                services = [code for code in fields[2].split(repeat) if re.fullmatch(r"[A-Z0-9]{1,3}", code)]
                if not services and not fields[12]:
                    continue
                row = {"code": "status", "status": _COVERAGE[fields[0]], "serviceTypeCodes": services,
                       "evidence_path": f"x12:EB:{index}"}
                if variable_ranges and fields[3]:
                    row["insuranceTypeCode"] = fields[3]
                if fields[12]:
                    qualifier, *procedure = fields[12].split(component)
                    if qualifier not in {"HC", "AD"} or len(procedure) != 1:
                        row = None
                        continue
                    row["service"] = {"system": "CPT", "value": procedure[0]}
                if len(fields) > 13 and fields[13]:
                    kind, *codes = fields[13].split(component)
                    row["diagnosis"] = [{"system": kind, "value": value} for value in codes] or {"unparsed": True}
                candidate.append(row)
                continue
            try:
                value = Decimal(fields[7] if fields[0] == "A" else fields[6])
                if not value.is_finite() or value < 0 or fields[0] == "A" and value > 1:
                    continue
            except InvalidOperation:
                continue
            services = [code for code in fields[2].split(repeat) if code]
            if any(not re.fullmatch(r"[A-Z0-9]{1,3}", code) for code in services):
                return []
            row = {"code": fields[0], "coverageLevelCode": fields[1], "serviceTypeCodes": services,
                   "timeQualifierCode": fields[5], "inPlanNetworkIndicatorCode": fields[11],
                   "evidence_path": f"x12:EB:{index}"}
            if fields[0] == "A":
                row["benefitPercent"] = str(value)
            else:
                row["benefitAmount"] = str(value)
            if fields[10]:
                row["authOrCertIndicator"] = fields[10]
            if (variable_ranges and fields[0] == "B" and fields[8] in {"8H", "M2"}
                    and fields[9] == fields[6] and not fields[4]):
                row["variable_quantity_qualifier"] = fields[8]
            elif fields[8] or fields[9] or fields[4]:
                # Quantity restrictions and named plan descriptions require scoped interpretation.
                row = None
                continue
            if fields[12]:
                qualifier, *procedure = fields[12].split(component)
                if qualifier not in {"HC", "AD"} or len(procedure) != 1:
                    row = None
                    continue
                row["service"] = {"system": "CPT", "value": procedure[0]}
            # EB14 carries the diagnosis composite. Never recover that row
            # as unconditional when its qualifier cannot be interpreted.
            if len(fields) > 13 and fields[13]:
                kind, *codes = fields[13].split(component)
                row["diagnosis"] = [{"system": kind, "value": code} for code in codes] or {"unparsed": True}
            candidate.append(row)
        elif row is not None and tag == "III" and fields[0] == "ZZ" and re.fullmatch(r"\d{2}", fields[1]):
            row.setdefault("placesOfService", []).append({"code": fields[1]})
        elif (variable_ranges and row is not None and row.get("code") == "status"
                and tag == "REF" and fields[0] in {"1L", "6P", "18", "IG"} and fields[1]):
            # Plan/group references do not change the active medical class.
            # Do not relax reference handling for financially scoped EB rows.
            continue
        elif (variable_ranges and row is not None and row.get('code') == 'status'
                and tag == 'LS' and fields[0] == '2120' and _related_entity_metadata(segments, index)):
            # Only the already parsed medical class is retained. No related
            # entity's network, contact, or financial terms are inferred.
            row = None
        elif row is not None and tag in {"DTP", "HSD", "LS", "REF", "III"}:
            # Keep rows with unhandled date, site, references, or limit qualifiers out of pricing.
            candidate.pop()
            row = None
        elif row is not None and tag == "MSG":
            row.setdefault("messages", []).append(fields[0])
    if expected_loop in members and "22" in members:
        first, last, _ = members[expected_loop]
        try:
            dob = date.fromisoformat(patient_dob).isoformat()
        except ValueError:
            dob = f"{patient_dob[:4]}-{patient_dob[4:6]}-{patient_dob[6:]}"
        matched_patient = (dob == details.get("birth_date")
            and identity.normalized(first) == identity.normalized(details.get("given_name"))
            and identity.normalized(last) == identity.normalized(details.get("family_name"))
            and identity.normalized(members["22"][2]) == identity.normalized(details.get("member_id")))
    if not (matched_patient and matched_provider and matched_payer and not rejected):
        return []
    candidate = [benefit for benefit in candidate if benefit["code"] != "D" or (
        benefit.get("service") and benefit.get("placesOfService") and
        [value.strip().rstrip(".").casefold() for value in benefit.get("messages") or []]
        == ["out-of-network allowed amount per unit"])]
    for benefit in candidate:
        if visit_dates:
            benefit["dates"] = {**visit_dates, **benefit.get("dates", {})}
    return candidate


def _scope(row: dict) -> tuple:
    level = str(row.get("coverageLevel") or row.get("coverageLevelCode") or "").upper()
    tier = _network_indicator(row)
    period = str(row.get("timeQualifierCode") or row.get("timeQualifier") or "").upper()
    return (row.get("code"), {"IND": "INDIVIDUAL", "FAM": "FAMILY", "ECH": "EMPLOYEE_AND_CHILDREN",
             "EMP": "EMPLOYEE_ONLY", "ESP": "EMPLOYEE_AND_SPOUSE"}.get(level, level),
            {"Y": "IN_NETWORK", "YES": "IN_NETWORK", "N": "OUT_OF_NETWORK",
             "NO": "OUT_OF_NETWORK", "W": "IN_AND_OUT_OF_NETWORK"}.get(tier, tier),
            _PERIOD.get(period, period), tuple(sorted(row.get("serviceTypeCodes") or [])), _procedure(row),
            None if qualifiers(row) is None else tuple(sorted(qualifiers(row))),
            tuple(sorted(str(pos.get("code")) for pos in row.get("placesOfService") or [] if isinstance(pos, dict))),
            tuple(sorted({" ".join(note.casefold().split()).rstrip(".")
                for note in _benefit_notes([row.get("messages"), row.get("additionalInformation")])})))


def _atomic_rows(row: dict):
    """Structured Stedi responses can expand repeated X12 service codes."""
    services = row.get("serviceTypeCodes") or []
    if len(services) <= 1:
        yield row
    else:
        for service in services:
            yield {**row, "serviceTypeCodes": [service]}


def _compatible_dates(left: dict, right: dict) -> bool:
    first, second = left.get("dates") or {}, right.get("dates") or {}
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    return all(first[key] == second[key] for key in first.keys() & second.keys())


def recover(payload: dict, details: dict, npi: str) -> dict | None:
    """Preserve structured evidence and conflicting rows. Fill omissions only."""
    from app.insurance.commercial import plan_details

    if payload.get("errors"):
        return None
    one_plan = len(plan_details(payload).get("names") or []) == 1
    structured = _stedi_entries({key: value for key, value in payload.items()
                                if key not in {"_prebooking_raw_rows", "_prebooking_raw_conflicts"}})
    existing = {}
    for row in structured:
        if row.get("code") in _FINANCIAL:
            for scoped in _atomic_rows(row):
                existing.setdefault(_scope(scoped), []).append(scoped)
    status_services = {code for row in structured if row.get("code") in {"status", "1", "6"}
                       for code in row.get("serviceTypeCodes") or []}
    rows, conflicts = [], []
    for row in (scoped for whole in _raw_rows(payload, details, npi) for scoped in _atomic_rows(whole)):
        if row.get("insuranceTypeCode") == "QM" and row.get("dates", {}).get("coordinationOfBenefits"):
            rows.append(row)
            continue
        if not one_plan or row.get("insuranceTypeCode") == "QM":
            continue
        if row["code"] == "status" and status_services.intersection(row["serviceTypeCodes"]):
            continue
        scope = _scope(row)
        matches = [match for key, candidates in existing.items()
                       if key[:-1] == scope[:-1] and (
                           key[-1] == scope[-1] or not key[-1] or not scope[-1])
                       for match in candidates if _compatible_dates(row, match)]
        if not matches:
            rows.append(row)
            continue
        left = row.get("benefitPercent") if row["code"] == "A" else row.get("benefitAmount")
        values = [(match, match.get("benefitPercent", match.get("percent"))
                   if row["code"] == "A" else match.get("benefitAmount")) for match in matches]
        if any(right is not None and (_same_percent(left, right) if row["code"] == "A"
               else _stedi_cents(left) == _stedi_cents(right)) for _, right in values):
            continue
        if all(right is None for _, right in values):
            rows.append(row)
            continue
        conflicts.extend({**row, "structured_evidence_path": match["evidence_path"]}
                         for match, right in values if right is not None)
    if not rows and not conflicts and not payload.get("_prebooking_raw_rows") and not payload.get("_prebooking_raw_conflicts"):
        return None
    return {**payload, "_prebooking_raw_rows": rows, "_prebooking_raw_conflicts": conflicts}


def _same_percent(left, right) -> bool:
    try:
        return Decimal(str(left)) == Decimal(str(right))
    except InvalidOperation:
        return False


def _raw_self_subscriber(payload: dict) -> dict | None:
    """Read one unambiguous self subscriber from its own payer 271."""
    segments, _, _ = _segments(payload.get("x12"))
    if ([row[:2] for row in segments if row[0] == "ST"] != [["ST", "271"]]
            or any(row[0] == "AAA" and len(row) > 1 and row[1] == "N" for row in segments)):
        return None
    loop = None
    payers, subscribers, dates = [], [], []
    for row in segments:
        if row[0] == "HL" and len(row) > 3:
            loop = row[3]
            if loop == "23":
                return None
        elif row[:2] == ["NM1", "PR"] and loop == "20" and len(row) > 9:
            payers.append(identity.normalized(row[9]))
        elif row[:3] == ["NM1", "IL", "1"] and loop == "22" and len(row) > 9 and row[8] == "MI":
            subscribers.append((row[4], row[3], row[9]))
        elif row[:2] == ["DMG", "D8"] and loop == "22" and len(row) > 2:
            dates.append(identity.birth_date(row[2]))
    payer = payload.get("payer") or {}
    from app.insurance.prebooking_requirements import bound_route_ids
    payer_ids = {identity.normalized(payload.get("payerId")), identity.normalized(payer.get("identification"))}
    if (len(payers) != 1 or not payers[0] or payers[0] not in payer_ids | bound_route_ids(payload)
            or len(subscribers) != 1 or len(dates) != 1 or not dates[0]):
        return None
    first, last, member = subscribers[0]
    if not identity.normalized(member) or any(not value.strip() or len(value) > 100
            or any(ord(char) < 32 for char in value) for value in (first, last)):
        return None
    return {"memberId": member, "dateOfBirth": dates[0],
            "name": {"person": {"firstName": first.strip(), "lastName": last.strip()}}}


def _subscriber_conflict(saved: dict, raw: dict) -> bool:
    from app.insurance import commercial
    name = commercial.payer_person(saved)
    return bool((saved.get("memberId") and identity.normalized(saved["memberId"]) != identity.normalized(raw["memberId"]))
            or (saved.get("dateOfBirth") and identity.birth_date(saved["dateOfBirth"]) != raw["dateOfBirth"])
            or any(name.get(field) and identity.normalized(name[field]) != identity.normalized(raw["name"]["person"][field])
                   for field in ("firstName", "lastName")))


def medicare_subscriber_identity(payload: dict, details: dict) -> dict | None:
    """Read one exact self subscriber from a trusted retained Medicare 271."""
    raw = _raw_self_subscriber(payload)
    if not raw or raw["dateOfBirth"] != details["birth_date"] or identity.normalized(raw["memberId"]) != identity.normalized(details.get("member_id")):
        return None
    if _subscriber_conflict(payload.get("subscriber") or {}, raw):
        return None
    return {**details, "given_name": raw["name"]["person"]["firstName"],
            "family_name": raw["name"]["person"]["lastName"], "relationship": "self"}


def raw_medicare_aliases(payload: dict, details: dict, provider_npi: str) -> set[str]:
    """Read REF*F6 only in a verified self subscriber's 2100C/2110C loops."""
    from app.insurance.prebooking_requirements import _MBI

    raw = medicare_subscriber_identity(payload, details)
    if not raw or raw_provider_npis(payload) != {provider_npi}:
        return set()
    if any(identity.normalized(raw[key]) != identity.normalized(details.get(key))
           for key in ("given_name", "family_name")):
        return set()
    segments, _, _ = _segments(payload.get("x12"))
    aliases = set()
    subscriber_loop = related_entity = False
    for row in segments:
        if row[0] == "HL":
            subscriber_loop = len(row) > 3 and row[3] == "22"
            related_entity = False
        elif row[:2] == ["LS", "2120"]:
            related_entity = True
        elif row[:2] == ["LE", "2120"]:
            related_entity = False
        elif subscriber_loop and not related_entity and row[:2] == ["REF", "F6"] and len(row) > 2:
            value = re.sub(r"[ -]", "", row[2]).upper()
            if _MBI.fullmatch(value):
                aliases.add(value)
    return aliases


def recover_self_subscriber(payload: dict, details: dict, provider_npi: str) -> dict:
    """Merge only missing structured identity from the current independently bound 271."""
    from app.insurance import commercial
    if (details.get("relationship") == "dependent" or payload.get("dependent") or payload.get("dependents")
            or not details.get("member_id") or not details.get("birth_date")
            or raw_provider_npis(payload) != {provider_npi}):
        return payload
    raw = _raw_self_subscriber(payload)
    if not raw:
        return payload
    saved = payload.get("subscriber") or {}
    if not isinstance(saved, dict):
        return payload
    entered = {"memberId": details["member_id"], "dateOfBirth": details["birth_date"],
               "name": {"person": {"firstName": details.get("given_name"), "lastName": details.get("family_name")}}}
    if _subscriber_conflict(saved, raw) or _subscriber_conflict(entered, raw):
        return {**payload, "_prebooking_identity_conflict": True}
    name = commercial.payer_person(saved)
    if all(saved.get(key) for key in ("memberId", "dateOfBirth")) and all(name.get(key) for key in ("firstName", "lastName")):
        return payload
    source_name = saved.get("name") if isinstance(saved.get("name"), dict) else {}
    existing_person = source_name.get("person") if isinstance(source_name.get("person"), dict) else {}
    person_name = {**raw["name"]["person"], **{key: name[key] for key in ("firstName", "lastName", "middleName") if name.get(key)},
                   **{key: existing_person[key] for key in ("prefix", "suffix") if existing_person.get(key)}}
    subscriber = {**saved, "memberId": saved.get("memberId") or raw["memberId"],
                  "dateOfBirth": saved.get("dateOfBirth") or raw["dateOfBirth"],
                  "name": {**source_name, "person": person_name}}
    return {**payload, "subscriber": subscriber, "_prebooking_identity_source": "raw_271"}
