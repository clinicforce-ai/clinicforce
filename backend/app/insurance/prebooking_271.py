"""Recover omitted financial rows from the X12 attached to the same Stedi reply."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from app.insurance import identity
from app.insurance.stedi_benefits.fields import _network_indicator, _procedure, _stedi_entries

_FINANCIAL = {"A", "B", "C", "G"}
_COVERAGE = {"1": "ACTIVE_COVERAGE", "6": "INACTIVE"}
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
                and re.fullmatch(r"\d{2}", segment[3])):
            rows.append({"code": segment[3], "location": location, "followupAction": segment[4]})
    return rows


def _raw_rows(payload: dict, details: dict, provider_npi: str) -> list[dict]:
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
            identifiers = {str(payer.get("identification") or ""), str(payload.get("payerId") or "")}
            matched_payer = bool(fields[8]) and fields[8] in identifiers
        elif tag == "NM1" and fields[0] == "1P" and loop == "21":
            matched_provider = fields[7] == "XX" and fields[8] == provider_npi
        elif tag == "NM1" and loop in {"22", "23"} and fields[0] in {"IL", "03"}:
            if loop in members:
                return []
            members[loop] = fields[3], fields[2], fields[8]
        elif tag == "DMG" and loop == expected_loop and fields[0] == "D8":
            patient_dob = fields[1]
        elif tag == "DTP" and loop == expected_loop and (not began_benefits or row is not None and fields[0] == "472"):
            if fields[0] not in {"472", "291", "307", "346", "347", "348", "349"}:
                if row is not None:
                    candidate.pop()
                    row = None
                continue
            try:
                raw_dates = fields[2].split("-")
                dates = [date.fromisoformat(f"{part[:4]}-{part[4:6]}-{part[6:]}").isoformat()
                         for part in raw_dates if re.fullmatch(r"\d{8}", part)]
                if len(dates) != len(raw_dates) or len(dates) not in {1, 2}:
                    return []
            except ValueError:
                return []
            if fields[0] == "472":
                bounds = {"start": dates[0], "end": dates[-1]}
                (row.setdefault("dates", {}) if row is not None else visit_dates)["service"] = bounds
            elif len(dates) == 2:
                visit_dates["plan"] = {"start": dates[0], "end": dates[1]}
            elif fields[0] in {"346", "347", "348", "349"}:
                visit_dates.setdefault("plan", {})["start" if fields[0] in {"346", "348"} else "end"] = dates[0]
        elif tag == "EB":
            began_benefits = True
            row = None
            if loop != expected_loop or fields[0] not in _FINANCIAL | _COVERAGE.keys():
                continue
            if fields[0] in _COVERAGE:
                services = [code for code in fields[2].split(repeat) if re.fullmatch(r"[A-Z0-9]{1,3}", code)]
                if not services:
                    continue
                row = {"code": "status", "status": _COVERAGE[fields[0]], "serviceTypeCodes": services,
                       "evidence_path": f"x12:EB:{index}"}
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
            if fields[8] or fields[9] or fields[4]:
                # Quantity restrictions and named plan descriptions require scoped interpretation.
                row = None
                continue
            if fields[12]:
                qualifier, *procedure = fields[12].split(component)
                if qualifier not in {"HC", "AD"} or len(procedure) != 1:
                    row = None
                    continue
                row["service"] = {"system": "CPT", "value": procedure[0]}
            candidate.append(row)
        elif row is not None and tag == "III" and fields[0] == "ZZ" and re.fullmatch(r"\d{2}", fields[1]):
            row.setdefault("placesOfService", []).append({"code": fields[1]})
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
    for benefit in candidate:
        if visit_dates:
            benefit["dates"] = {**visit_dates, **benefit.get("dates", {})}
    return candidate


def _scope(row: dict) -> tuple:
    level = str(row.get("coverageLevel") or row.get("coverageLevelCode") or "").upper()
    tier = _network_indicator(row)
    period = str(row.get("timeQualifierCode") or row.get("timeQualifier") or "").upper()
    return (row.get("code"), {"IND": "INDIVIDUAL", "FAM": "FAMILY"}.get(level, level),
            {"Y": "IN_NETWORK", "YES": "IN_NETWORK", "N": "OUT_OF_NETWORK",
             "NO": "OUT_OF_NETWORK", "W": "IN_AND_OUT_OF_NETWORK"}.get(tier, tier),
            _PERIOD.get(period, period), tuple(sorted(row.get("serviceTypeCodes") or [])), _procedure(row))


def recover(payload: dict, details: dict, npi: str) -> dict | None:
    """Preserve structured evidence and conflicting rows. Fill omissions only."""
    from app.insurance.commercial import plan_details

    if len(plan_details(payload).get("names") or []) != 1 or payload.get("errors"):
        return None
    structured = _stedi_entries(payload)
    existing = {_scope(row) for row in structured if row.get("code") in _FINANCIAL}
    status_services = {code for row in structured if row.get("code") in {"status", "1", "6"}
                       for code in row.get("serviceTypeCodes") or []}
    rows = [row for row in _raw_rows(payload, details, npi)
            if _scope(row) not in existing and (row["code"] != "status"
                or not status_services.intersection(row["serviceTypeCodes"]))]
    if not rows:
        return None
    return {**payload, "_prebooking_raw_rows": rows}
