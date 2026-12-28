"""Read dated MA and MSP enrollment from a patient-bound CMS 271."""
from __future__ import annotations

from datetime import date
import re

from app.insurance import commercial, identity, prebooking, prebooking_271, prebooking_requirements
from app.insurance.stedi_benefits.fields import _benefit_notes, _stedi_entries

_PLAN_TYPES = {"HN": "HMO", "IN": "Indemnity", "PR": "PPO", "PS": "POS"}
_MSP_CODES = {"12": "working_aged", "13": "esrd", "14": "liability",
              "15": "workers_compensation", "16": "other", "41": "other", "42": "other",
              "43": "disability", "47": "liability", "AP": "liability", "WC": "workers_compensation"}
_MSP_TYPES = {"MEDICARE_SECONDARY_WORKING_AGED": "working_aged",
              "MEDICARE_SECONDARY_END_STAGE_RENAL_DISEASE": "esrd",
              "MEDICARE_SECONDARY_DISABLED_BENEFICIARY": "disability",
              "MEDICARE_SECONDARY_WORKERS_COMPENSATION": "workers_compensation",
              "MEDICARE_SECONDARY_NO_FAULT_INSURANCE": "liability", "MEDICARE_SECONDARY_OTHER_LIABILITY": "liability"}
_BILL_OPTION = re.compile(r"\bMA Bill Option Code\s*[-–—:]\s*([ABC12])\b", re.I)


def _day(value: str) -> str:
    if re.fullmatch(r"\d{8}", value):
        value = f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return date.fromisoformat(value).isoformat()


def _period_applies(window: object, day: str) -> bool:
    if isinstance(window, dict):
        start, end = window.get("start"), window.get("end")
    elif isinstance(window, str):
        start, _, end = window.partition("-") if re.fullmatch(r"\d{8}(?:-\d{8})?", window) else (window, "", "")
    else:
        return False
    try:
        return bool(start or end) and (not start or _day(start) <= day) and (not end or day <= _day(end))
    except (TypeError, ValueError):
        return False


def _primary_contact(row: dict) -> tuple[str | None, str | None]:
    from app.insurance.prebooking_payer_call import _telephone

    names, phones = set(), set()
    for entity in row.get("relatedEntities") or row.get("benefitsRelatedEntities") or []:
        if not isinstance(entity, dict) or str(entity.get("type") or entity.get("entityIdentifierCode") or "").upper() not in {"PRP", "PRIMARY_PAYER"}:
            continue
        name = entity.get("name")
        name = name.get("organization") if isinstance(name, dict) else entity.get("entityName")
        if isinstance(name, str) and name.strip():
            names.add(name.strip())
            if phone := _telephone(entity):
                phones.add(phone)
    return (next(iter(names)), next(iter(phones)) if len(phones) == 1 else None) if len(names) == 1 else (None, None)


def _raw_rows(payload: dict, details: dict, npi: str) -> list[dict]:
    segments, _, repeat = prebooking_271._segments(payload.get("x12"))
    raw = prebooking_271.medicare_subscriber_identity(payload, details)
    if (not raw or prebooking_271.raw_provider_npis(payload) != {npi}
            or any(identity.normalized(raw[key]) != identity.normalized(details[key])
                   for key in ("given_name", "family_name"))):
        return []
    loop = ""
    row = None
    rows = []
    in_entity = False
    for segment in segments:
        tag, *fields = segment
        fields += [""] * max(0, 9 - len(fields))
        if tag == "HL":
            loop, row, in_entity = fields[2], None, False
        elif loop != "22":
            continue
        elif tag == "EB":
            in_entity, row = False, None
            if "30" in fields[2].split(repeat) and (
                fields[0] == "U" and fields[3] in _PLAN_TYPES
                or fields[0] == "R" and fields[3] in _MSP_CODES
            ):
                row = {"code": fields[0], "insuranceTypeCode": fields[3], "serviceTypeCodes": ["30"]}
                rows.append(row)
        elif row is not None:
            if tag == "DTP" and fields[0] == "290" and fields[1] in {"D8", "RD8"}:
                form = r"\d{8}" if fields[1] == "D8" else r"\d{8}-\d{8}"
                row["dates"] = {"coordinationOfBenefits": fields[2] if re.fullmatch(form, fields[2]) else {}}
            elif tag == "MSG":
                row.setdefault("messages", []).append(fields[0])
            elif tag == "REF" and row["code"] == "U" and fields[0] == "N6":
                row.update(plan_number=fields[1], plan_name=fields[2])
            elif tag == "REF" and row["code"] == "U" and fields[0] == "18":
                row["contract_number"] = fields[1]
            elif tag == "REF" and row["code"] == "R" and fields[0] == "IG":
                row["policy_number"] = fields[1].strip()
            elif tag == "LS" and fields[0] == "2120":
                in_entity = True
            elif tag == "LE":
                in_entity = False
            elif tag == "NM1" and in_entity and fields[:2] == ["PRP", "2"]:
                row.setdefault("relatedEntities", []).append({"type": "PRIMARY_PAYER", "name": {"organization": fields[2]}})
            elif tag == "PER" and in_entity and row.get("relatedEntities"):
                phones = [fields[index + 1] for index in (2, 4, 6) if fields[index] == "TE"]
                row["relatedEntities"][-1].setdefault("contacts", []).append({"phoneNumbers": phones})
    return rows


def _structured_rows(payload: dict) -> list[dict]:
    rows = _stedi_entries(payload)
    for plan in payload.get("plans") or []:
        if not isinstance(plan, dict):
            continue
        for row in (plan.get("benefits") or {}).get("contactFollowingEntityForInformation") or []:
            if isinstance(row, dict) and isinstance(row.get("service"), dict) and row["service"].get("system") == "STC":
                rows.append({**row, "code": "U", "serviceTypeCodes": [row["service"].get("value")]})
    return rows


def enrollment(payload: dict, details: dict, payer: dict, npi: str, day: str,
               *, current_inquiry: bool) -> dict:
    """An active Part B entitlement can coexist with both MA and MSP."""
    if (not prebooking_requirements.same_payer(payload, payer)
            or not npi or (payload.get("provider") or {}).get("npi") != npi
            or not prebooking.matches_identity(payload, details)
            or commercial.eligibility_errors(payload) or prebooking_271.rejection_rows(payload)):
        return {}
    ma, msp = [], []
    for row in [*_structured_rows(payload), *_raw_rows(payload, details, npi)]:
        if "30" not in (row.get("serviceTypeCodes") or []):
            continue
        dates = row.get("dates") or row.get("benefitsDateInformation") or {}
        if not isinstance(dates, dict):
            continue
        window = next((dates[key] for key in ("coordinationOfBenefits", "eligibility", "plan") if key in dates), None)
        if not (_period_applies(window, day) if window is not None else current_inquiry):
            continue
        kind = str(row.get("insuranceTypeCode") or row.get("insuranceType") or "").upper()
        additional = row.get("additionalInformation")
        plan = additional.get("plan") if isinstance(additional, dict) else None
        person_plan = plan if isinstance(plan, dict) else {}
        option = next((match[1].upper() for note in _benefit_notes(row.get("messages"))
                       if (match := _BILL_OPTION.search(note))), None)
        insurer, phone = _primary_contact(row)
        if row["code"] == "U" and (option or kind in _PLAN_TYPES):
            ma.append({"insurer": insurer, "phone": phone, "plan_type": _PLAN_TYPES.get(kind) or prebooking.plan_type(payload),
                       "plan_name": row.get("plan_name") or person_plan.get("name"),
                       "plan_number": row.get("plan_number") or person_plan.get("number"),
                       "contract_number": row.get("contract_number"), "bill_option": option})
        if row["code"] == "R" and (reason := _MSP_CODES.get(kind) or _MSP_TYPES.get(kind)):
            msp.append({"primary_payer": insurer, "reason": reason, "phone": phone,
                        "dated": window is not None, "policy_number": row.get("policy_number")})
    answer = {}
    if ma:
        choices = {key: {identity.normalized(value): value for row in ma
                         if isinstance((value := row[key]), str) and value} for key in ma[0]}
        answer["medicare_advantage"] = {key: next(iter(values.values())) if len(values) == 1 else None
                                        for key, values in choices.items()}
        answer["medicare_advantage"]["conflicting"] = any(len(values) > 1 for key, values in choices.items()
                                                          if key != "phone")
    if msp:
        payers = {row["primary_payer"] for row in msp if row["primary_payer"]}
        reasons = {row["reason"] for row in msp}
        phones = {row["phone"] for row in msp if row["phone"]}
        answer["medicare_secondary"] = {"primary_payer": next(iter(payers)) if len(payers) == 1 else None,
                                       "reason": next(iter(reasons)) if len(reasons) == 1 else "unknown",
                                       "phone": next(iter(phones)) if len(payers) == len(phones) == 1 else None}
        confirmed = answer["medicare_secondary"]
        references = {identity.normalized(row["policy_number"]) for row in msp if row["policy_number"]}
        if (confirmed["reason"] in {"working_aged", "disability"} and confirmed["primary_payer"]
                and any(row["dated"] and row["primary_payer"] == confirmed["primary_payer"] for row in msp)
                and len(references) <= 1):
            confirmed.update(dated_employer_group=True, policy_number=next(iter(references), None))
    return answer


def complete_hets_for_request_date(raw: list[list[str]], repeat: str, day: str) -> bool:
    """An absent service echo is usable only in a complete, uncontradicted 271."""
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
