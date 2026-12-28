"""Parse and qualify fields from a Stedi 271 eligibility response."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, ROUND_HALF_UP


def _deductible_message(note: str) -> bool | None:
    """Interpret complete, unqualified phrases; preserve conditional prose."""
    text = note.strip().rstrip('.').casefold()
    if re.fullmatch(r'(?:deductible (?:does not apply|waived)|no deductible|not subject to deductible|copay (?:applies )?before deductible)', text):
        return False
    if text == "deductible applies to all benefits unless otherwise indicated":
        return True
    if re.fullmatch(r'(?:(?:\$[\d,.]+ )?copay(?:ment)? )?(?:applies )?(?:after deductible(?: is met)?|subject to deductible|deductible applies)', text):
        return True
    return None



def eligibility_errors(payload: dict) -> list[dict]:
    """Both Stedi layouts can put AAA errors on the subscriber or dependent."""
    rows = list(payload.get('errors') or [])
    parties = [payload.get('subscriber'), payload.get('dependent'), *(payload.get('dependents') or [])]
    for party in parties:
        if isinstance(party, dict):
            rows.extend(party.get('aaaErrors') or [])
    return [row for row in rows if isinstance(row, dict)]



def _stedi_cents(value: object) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except Exception:
        return None
    if not amount.is_finite() or amount < 0 or amount > Decimal("1000000"):
        return None
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))



def _stedi_entries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep source scope and paths while adapting both Stedi response layouts."""
    def with_place(row: dict) -> dict:
        if row.get('placesOfService'):
            return row
        additional = row.get('eligibilityAdditionalInformationList') or row.get('eligibilityAdditionalInformation') or []
        if isinstance(additional, dict):
            additional = [additional]
        places = [str(item.get('industryCode')) for item in additional if isinstance(item, dict)
                  and str(item.get('codeListQualifierCode') or '').upper() == 'ZZ'
                  and re.fullmatch(r'\d{2}', str(item.get('industryCode') or ''))]
        return {**row, 'placesOfService': [{'code': code} for code in places]} if places else row

    entries = [{**with_place(row), "evidence_path": f"benefitsInformation[{i}]"}
               for i, row in enumerate(payload.get("benefitsInformation") or []) if isinstance(row, dict)]
    for index, plan in enumerate(payload.get("plans") or []):
        if not isinstance(plan, dict):
            continue
        for i, row in enumerate(plan.get("benefitsInformation") or []):
            if isinstance(row, dict):
                entries.append({**with_place(row), "plan_index": index, "evidence_path": f"plans[{index}].benefitsInformation[{i}]"})
        benefits = plan.get("benefits") or {}
        if not isinstance(benefits, dict):
            continue
        for category, code in (("statuses", "status"), ("coInsurance", "A"), ("coPayment", "B"),
                               ("deductible", "C"), ("outOfPocket", "G"), ("limitations", "F"),
                               ("exclusions", "I"), ("nonCovered", "I"), ("benefitDescription", "D"),
                               ("coverageBasis", "D"), ("otherOrAdditionalPayer", "R")):
            for i, row in enumerate(benefits.get(category) or []):
                if not isinstance(row, dict):
                    continue
                # Cigna reports attribution enrollment metadata as an EB exclusion.
                # It is not a medical-service exclusion or an inactive plan status.
                if (category == "exclusions" and str(payload.get("payerId") or "") == "62308"
                        and not _procedure(row)
                        and isinstance(row.get("service"), dict)
                        and row["service"].get("value") == "30"
                        and [note.strip().casefold() for note in _benefit_notes(row.get("messages"))]
                            == ["attribution status - not applicable"]):
                    continue
                service = row.get("service") or {}
                stcs = ([str(service["value"])] if isinstance(service, dict) and
                        str(service.get("system") or "").upper() == "STC" and service.get("value") else row.get("serviceTypeCodes") or [])
                entries.append({**row, "code": code, "benefitAmount": row.get("amount"),
                                "timeQualifier": row.get("timePeriod"), "serviceTypeCodes": stcs,
                                "plan_index": index, "planCoverage": plan.get("name"),
                                "evidence_path": f"plans[{index}].benefits.{category}[{i}]"})
    return [*entries, *(payload.get("_prebooking_raw_rows") or []), *(payload.get("_prebooking_linked_rows") or [])]


def coverage_kind(row: dict, payload: dict) -> str:
    """Use an explicit coverage name; benefit network labels are not products."""
    plans = payload.get('plans') or []
    index = row.get('plan_index')
    plan = plans[index] if type(index) is int and 0 <= index < len(plans) and isinstance(plans[index], dict) else {}
    name = str(row.get('planCoverage') or row.get('planCoverageDescription') or plan.get('name') or '').casefold()
    if (re.search(r'\b(?:vision|spectera|dental|pharmacy|prescription|drug|hearing)\b', name)
            or re.search(r'\b(?:pdp|part\s+d)\b', name)
            and not re.search(r'\bmedicare\s+advantage\b', name)):
        return 'supplementary'
    # An explicitly nonmedical service category is not an office benefit even
    # when the payer leaves its plan name blank or reuses the medical name.
    service_codes = {str(code).upper() for code in row.get('serviceTypeCodes') or []}
    if service_codes and service_codes <= {'35', '88', '89', '90', '91', '92', 'B2', 'B3',
                                           'AL', 'AM', 'AO'}:
        return 'supplementary'
    return 'medical' if name else 'unassigned'


def separate_supplementary_plan(payload: dict) -> bool:
    """A pharmacy service within one medical plan is not another plan."""
    plans = [plan for plan in payload.get('plans') or [] if isinstance(plan, dict)]
    rows = _stedi_entries(payload)
    if len(plans) > 1 and any(coverage_kind(row, payload) == 'supplementary'
                              for row in rows):
        return True
    if any(row.get('code') == 'status' and '30' in (row.get('serviceTypeCodes') or [])
           and str(row.get('status') or '').upper() in {'INACTIVE', 'INACTIVE_COVERAGE'}
           for row in rows):
        return True
    names = [str(plan.get('name') or '') for plan in plans]
    names.extend(str(row.get(key) or '') for row in rows
                 for key in ('planCoverage', 'planCoverageDescription'))
    return any(name and coverage_kind({'planCoverage': name}, payload) == 'supplementary'
               for name in names)


def oop_plan_association(row: dict, payload: dict) -> str:
    kind = coverage_kind(row, payload)
    if kind != 'unassigned':
        return kind
    from app.insurance.stedi_payers import original_medicare_271
    if (original_medicare_271(payload) and row.get('insuranceType') == 'MEDICARE_PART_B'
            and '30' in (row.get('serviceTypeCodes') or [])):
        return 'medical'
    index = row.get('plan_index')
    plans = payload.get('plans') or []
    notes = ' '.join(_benefit_notes([row.get('messages'), row.get('additionalInformation')])).upper()
    if (type(index) is int and 0 <= index < len(plans)
            and set(row.get('serviceTypeCodes') or []) == {'30'}
            and str(row.get('coverageLevel') or '').upper() in {'INDIVIDUAL', 'IND', 'FAMILY', 'FAM'}
            and _network_indicator(row) in {'Y', 'YES', 'IN_NETWORK', 'N', 'NO',
                                            'OUT_OF_NETWORK', 'W', 'IN_AND_OUT_OF_NETWORK'}
            and str(row.get('timeQualifier') or row.get('timeQualifierCode') or '').upper()
                in {'23', 'CALENDAR_YEAR', '22', 'SERVICE_YEAR', 'CONTRACT', '24', 'YEAR_TO_DATE', '29', 'REMAINING'}):
        plan = plans[index]
        statuses = ((plan.get('benefits') or {}).get('statuses') or []) if isinstance(plan, dict) else []
        medical = [status for status in statuses if isinstance(status, dict)
                   and isinstance(status.get('service'), dict) and status['service'].get('value') == '30'
                   and str(status.get('status') or '').upper() in {'ACTIVE', 'ACTIVE_COVERAGE'}
                   and coverage_kind(status, payload) == 'medical']
        same_plan_30 = [benefit for category in (plan.get('benefits') or {}).values()
                        if isinstance(category, list) for benefit in category if isinstance(benefit, dict)
                        and isinstance(benefit.get('service'), dict)
                        and benefit['service'].get('value') == '30']
        names = {str(benefit.get('planCoverageDescription') or benefit.get('planCoverage') or '').strip().casefold()
                 for benefit in same_plan_30 if benefit.get('planCoverageDescription') or benefit.get('planCoverage')}
        # UHC can put a vision status beside the medical HMO status in one
        # plan. Its unnamed STC 30 limit carries the medical insurance type.
        hmo_type = 'HEALTH_MAINTENANCE_ORGANIZATION_HMO_MEDICARE_RISK'
        if (row.get('code') == 'G' and row.get('insuranceType') == hmo_type
                and len(plans) == 1 and len(medical) == 1 and medical[0].get('insuranceType') == hmo_type
                and str(payload.get('payerId') or '') in {'87726', 'KMQTZ'}
                and not re.search(r'\b(?:DENTAL|VISION|PHARMACY|PRESCRIPTION|RX|HEARING)\b', notes)
                and all(coverage_kind(other, payload) == 'supplementary'
                        and other.get('insuranceType') != hmo_type
                        for other in same_plan_30 if other.get('status') and other is not medical[0])):
            return 'medical'
        if (medical and re.search(r'\bDIAGNOSTIC MEDICAL PROCEDURE\s*-\s*PROFESSIONAL\b', notes)
                and not re.search(r'\b(?:DENTAL|VISION|PHARMACY|PRESCRIPTION|RX|HEARING)\b', notes)):
            return 'medical'
        if (medical and not any(coverage_kind(benefit, payload) == 'supplementary'
                                for benefit in same_plan_30) and len(names) == 1):
            return 'medical'
    insurance_type = str(row.get('insuranceType') or row.get('insuranceTypeCode') or '').upper()
    if (row.get('code') == 'G' and insurance_type == 'COMMERCIAL' and index == 0 and len(plans) == 1
            and set(row.get('serviceTypeCodes') or []) == {'30'} and choice_plus_271(payload)):
        return 'medical'
    if '30' in {str(code) for code in row.get('serviceTypeCodes') or []} and re.search(r'\bINT MED AND RX\b', notes):
        return 'medical'
    if insurance_type in {'PPO', 'PREFERRED_PROVIDER_ORGANIZATION',
                          'PREFERRED_PROVIDER_ORGANIZATION_PPO'} and 'COMBINED' in notes:
        return 'medical_candidate'
    return 'unassigned'


def choice_plus_271(payload: dict) -> bool:
    return (str(payload.get('payerId') or '') in {'87726', 'KMQTZ'}
            and [name.casefold() for name in plan_details(payload)['names']] == ['unitedhealthcare choice plus'])



def _procedure(row: dict) -> str:
    service = row.get("service") or {}
    if isinstance(service, dict) and str(service.get("system", "")).upper() in {"CPT", "HCPCS", "CDT"}:
        return str(service.get("value") or "")
    return str((row.get("compositeMedicalProcedureIdentifier") or {}).get("procedureCode") or "")



def _network_indicator(row: dict) -> str:
    network = row.get("network")
    return str((network.get("indicator") or network.get("code") or "") if isinstance(network, dict)
               else row.get("inPlanNetworkIndicatorCode") or row.get("inPlanNetworkIndicator") or "").upper()



def payer_person(person: dict) -> dict:
    name = (person.get('name') or {}).get('person') or person
    return {**{key: name.get(key) for key in ('firstName', 'lastName', 'middleName')},
            **{key: person.get(key) for key in ('memberId', 'dateOfBirth')}}



def plan_details(payload: dict) -> dict:
    rows = _stedi_entries(payload)
    payer = payload.get('payer') or {}
    response_payer = payer.get('name') if isinstance(payer, dict) else None
    response_payer_name = (response_payer.get('organization') if isinstance(response_payer, dict)
                           else response_payer if isinstance(response_payer, str) else None)
    names = list(dict.fromkeys(str(row.get("planCoverage") or row.get("planCoverageDescription") or "").strip()
                              for row in rows if not row.get("serviceTypeCodes") or "30" in row["serviceTypeCodes"]))
    names = list(dict.fromkeys([str(plan['name']).strip() for plan in payload.get('plans', [])
                               if isinstance(plan, dict) and plan.get('name')] + [name for name in names if name]))
    supplementary = [name for name in names if coverage_kind({'planCoverage': name}, payload) == 'supplementary']
    names = [name for name in names if name not in supplementary]
    # Some payers put product identifiers on the active STC 30 status rather
    # than on the subscriber. Bind them to the sole named medical plan.
    status_info = [row.get('additionalInformation') for row in rows
        if len(names) == 1 and len(payload.get('plans') or []) == 1
        and row.get('code') == 'status'
        and str(row.get('status') or '').upper() in {'ACTIVE', 'ACTIVE_COVERAGE'}
        and '30' in (row.get('serviceTypeCodes') or [])
        and str(row.get('planCoverage') or row.get('planCoverageDescription') or '').strip() == names[0]
        and isinstance(row.get('additionalInformation'), dict)]
    status_info = status_info[0] if len(status_info) == 1 else {}
    # Humana can label the plan "Humana Honor" and state its Medicare PPO
    # program only in the active STC 30 status message. Keep the actual plan
    # name separate from this payer-provided product-family evidence.
    medicare_ppo_evidence = next((row['evidence_path'] for row in rows
        if len(names) == 1 and row.get('code') == 'status'
        and str(row.get('status') or '').upper() in {'ACTIVE', 'ACTIVE_COVERAGE'}
        and '30' in (row.get('serviceTypeCodes') or [])
        and str(row.get('planCoverage') or row.get('planCoverageDescription') or '').strip() == names[0]
        and any(re.fullmatch(r'Medicare(?: Advantage)? PPO', note.strip(), re.I)
                for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]))), None)
    medicare_hmo_evidence = next((row['evidence_path'] for row in rows
        if len(names) == 1 and row.get('code') == 'status'
        and str(row.get('status') or '').upper() in {'ACTIVE', 'ACTIVE_COVERAGE'}
        and '30' in (row.get('serviceTypeCodes') or [])
        and str(row.get('planCoverage') or row.get('planCoverageDescription') or '').strip() == names[0]
        and str(row.get('insuranceType') or '').upper()
            == 'HEALTH_MAINTENANCE_ORGANIZATION_HMO_MEDICARE_RISK'), None)
    subscriber = payload.get("subscriber") or {}
    info = payload.get("planInformation") or {}
    additional = (payload.get('dependent') or subscriber).get("additionalInformation") or subscriber.get('additionalInformation') or {}
    network_names = list(dict.fromkeys(str(network.get('name') or '').strip()
                                        for person in (subscriber, payload.get('dependent') or {})
                                        if isinstance(person, dict)
                                        for network in [((person.get('additionalInformation') or {}).get('planNetwork') or {})]
                                        if isinstance(network, dict) and network.get('name')))
    group = (subscriber.get("groupNumber") or info.get("groupNumber")
             or (additional.get("group") or {}).get("number")
             or status_info.get('groupOrPolicyNumber'))
    # BlueCard's verification party identifies the home plan; it is separate
    # from the local route and says nothing about this provider's participation.
    verifying_parties = {}
    for row in rows:
        if (row.get('code') != 'status' or '30' not in (row.get('serviceTypeCodes') or [])
                or str(row.get('status') or '').upper() not in {'ACTIVE', 'ACTIVE_COVERAGE'}
                or coverage_kind(row, payload) == 'supplementary'):
            continue
        for index, entity in enumerate(row.get('relatedEntities') or []):
            if not isinstance(entity, dict) or entity.get('type') != 'PARTY_PERFORMING_VERIFICATION':
                continue
            name = entity.get('name') or {}
            name = name.get('organization') if isinstance(name, dict) else name
            payer_id = str(entity.get('payerId') or '').strip()
            if isinstance(name, str) and name.strip() and payer_id:
                verifying_parties.setdefault((name.strip(), payer_id),
                                             f"{row['evidence_path']}.relatedEntities[{index}]")
    # Do not join a verification party from one plan to a product from another.
    verifier = (next(iter(verifying_parties)) if len(verifying_parties) == 1
                and len(names) == 1 and len(payload.get('plans') or []) <= 1 else None)
    # A short display label cannot identify a federal product by itself. The
    # member-bound enrollment code and an FEP source marker must agree.
    fep_paths = [row['evidence_path'] for row in rows if any(
        'fepblue.org' in note.casefold() for field in ('messages', 'additionalInformation')
        for note in _benefit_notes(row.get(field)))]
    if 'fepblue.org' in str(payload.get('x12') or '').casefold():
        fep_paths.append('x12')
    fep_basic = (len(names) == 1 and names[0].strip().casefold() == 'basic'
                 and str(group or '').strip().upper() == '33A' and bool(fep_paths)
                 and str(subscriber.get('memberId') or '').upper().startswith('R'))
    fep_standard = (len(names) == 1 and names[0].strip().casefold() == 'standard'
                    and str(group or '').strip() == '105' and bool(fep_paths)
                    and re.fullmatch(r'R\d{8}', str(subscriber.get('memberId') or '').upper()) is not None)
    fep_product = 'FEP Blue Basic PSHB' if fep_basic else 'FEP Blue Standard FEHB' if fep_standard else None
    return {"names": names, "supplementary_names": supplementary,
            "medicare_ppo_evidence": medicare_ppo_evidence,
            "medicare_hmo_evidence": medicare_hmo_evidence,
            "response_payer_name": str(response_payer_name).strip() if response_payer_name else None,
            "plan_number": (subscriber.get("planNumber") or info.get("planNumber")
                            or (additional.get('plan') or {}).get('number')
                            or (status_info.get('plan') or {}).get('number')),
            "group_number": group,
            "group_name": str((additional.get('group') or {}).get('name') or '').strip() or None,
            "verification_payer": ({'name': verifier[0], 'payer_id': verifier[1],
                                     'evidence_path': verifying_parties[verifier]} if verifier else None),
            "network_names": network_names, "source": "Stedi", "verified_card_network": "BlueCard PPO" if verifier and payload.get("_prebooking_card_bluecard_ppo") in ("ecw_card_visible", "ecw_card_cache", "uploaded_card") else None,
            "identified_product": fep_product,
            "product_evidence": ({'plan': 'plans[0].name',
                                  'enrollment': 'subscriber.additionalInformation.group.number'
                                  if not subscriber.get('groupNumber') and not info.get('groupNumber') else
                                  'subscriber.groupNumber' if subscriber.get('groupNumber') else 'planInformation.groupNumber',
                                  'fep_reference': fep_paths[0],
                                  'published_rule': '2026 OPM PSHB brochure 71-020' if fep_basic
                                  else '2026 OPM FEHB brochure 71-005'} if fep_product else None)}



def reported_stedi_options(payload: dict[str, Any], service_type_code: str) -> list[dict[str, Any]]:
    """Preserve distinct payer terms without selecting one for a price calculation."""
    kinds = {"A": "coinsurance", "B": "copay", "C": "deductible", "G": "out_of_pocket", "F": "limit"}
    result = []
    def dated_fields(value: Any, source: str) -> dict[str, str]:
        if not isinstance(value, dict):
            return {}
        fields = {}
        for key, item in value.items():
            if isinstance(item, str):
                fields[f"{source}.{key}"] = item
            elif isinstance(item, dict):
                start, end = item.get('start'), item.get('end')
                if isinstance(start, str) or isinstance(end, str):
                    fields[f"{source}.{key}"] = f"{start or 'start not returned'} to {end or 'end not returned'}"
        return fields
    for row in _stedi_entries(payload):
        code = str(row.get("code") or "").upper()
        service_types = [str(value) for value in row.get("serviceTypeCodes") or []]
        if code not in kinds:
            continue
        indicator = _network_indicator(row)
        raw_percent = row.get("benefitPercent") if row.get("benefitPercent") is not None else row.get("percent")
        try:
            percent = Decimal(str(raw_percent)) if raw_percent is not None else None
            if percent is not None and Decimal("0") <= percent <= Decimal("1"):
                percent *= 100
            if percent is not None and not Decimal("0") <= percent <= Decimal("100"):
                percent = None
        except (ArithmeticError, TypeError, ValueError):
            percent = None
        def note_text(value: Any) -> str:
            if isinstance(value, str):
                return value
            if isinstance(value, list):
                return " ".join(filter(None, (note_text(item) for item in value)))
            if isinstance(value, dict):
                return " ".join(filter(None, (note_text(value.get(key)) for key in ("description", "message", "text", "messages"))))
            return ""
        plans = payload.get('plans') or []
        index = row.get('plan_index')
        plan = plans[index] if isinstance(index, int) and 0 <= index < len(plans) and isinstance(plans[index], dict) else {}
        effective_dates = {
            **dated_fields(plan.get('dates'), 'plan'),
            **dated_fields(plan.get('planDateInformation'), 'plan date information'),
            **dated_fields(row.get('benefitsDateInformation'), 'benefit schedule'),
            **dated_fields(row.get('dates'), 'benefit row'),
        }
        result.append({"id": row["evidence_path"], "kind": kinds[code], "service_type_code": ", ".join(service_types),
                       "procedure_code": _procedure(row), "coverage_level": row.get("coverageLevel") or row.get("coverageLevelCode"),
                       "diagnosis_scoped": bool(row.get("diagnosis")),
                       "places_of_service": [str(place["code"]) for place in row.get("placesOfService") or []
                                             if isinstance(place, dict) and place.get("code")],
                       "plan_index": row.get("plan_index"), "plan_name": row.get("planCoverage") or row.get("planCoverageDescription"),
                       "plan_association": oop_plan_association(row, payload) if code in {'C', 'G'} else coverage_kind(row, payload),
                       "insurance_type": row.get('insuranceType') or row.get('insuranceTypeCode'),
                       "network": indicator, "time_period": str(row.get("timeQualifierCode") or row.get("timeQualifier") or ""),
                       "effective_dates": effective_dates,
                       "amount_cents": _stedi_cents(row.get("benefitAmount")),
                       "quantity": row.get('quantity') if isinstance(row.get('quantity'), dict) else None,
                       "percent": str(percent) if percent is not None else None,
                       "payer_note": note_text([row.get("messages"), row.get("additionalInformation")])})
    return result



def _dates_apply(dates: dict, service_date: str) -> bool:
    """Check documented eligibility/plan bounds without treating an annual total as remaining."""
    from datetime import date
    visit = date.fromisoformat(service_date)
    for key, value in dates.items():
        if key not in {'planBegin', 'planEnd', 'eligibilityBegin', 'eligibilityEnd', 'benefitBegin', 'benefitEnd', 'service', 'plan', 'eligibility', 'benefit', 'policyEffective', 'policyExpiration'} or not value:
            continue
        if isinstance(value, dict):
            start, end = value.get('start'), value.get('end')
            if start and visit < date.fromisoformat(str(start)):
                return False
            if end and visit > date.fromisoformat(str(end)):
                return False
            continue
        parts = str(value).split('-') if re.fullmatch(r'\d{8}-\d{8}', str(value)) else [str(value)]
        parsed = [date.fromisoformat(f'{part[:4]}-{part[4:6]}-{part[6:]}' if re.fullmatch(r'\d{8}', part) else part) for part in parts]
        if len(parsed) == 2:
            if not parsed[0] <= visit <= parsed[1]:
                return False
        elif key.endswith(('Begin', 'Effective')) and visit < parsed[0]:
            return False
        elif key.endswith(('End', 'Expiration')) and visit > parsed[0]:
            return False
    return True



def _benefit_notes(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [note for item in value for note in _benefit_notes(item)]
    if isinstance(value, dict):
        return [note for key in ('description', 'message', 'text', 'messages') for note in _benefit_notes(value.get(key))]
    return []



def coverage_evidence(payload: dict, service_date: str | None, entries: list[dict] | None = None) -> dict:
    """Preserve payer status independently of date-filtered cost-sharing rows."""
    rows = [row for row in _stedi_entries(payload) if not row.get('serviceTypeCodes') or '30' in row['serviceTypeCodes']] if entries is None else entries
    statuses = [row for row in rows if row.get('code') in {'status', '1', '2', '3', '4', '5', '6', '7', '8', 'I'}]
    text = ' '.join(str(row.get('status') or '') for row in statuses).lower()
    inactive = any(row.get('code') in {'6', '7', '8', 'I'} for row in statuses) or bool(re.search(r'\b(inactive|ineligible|terminated|cancelled|canceled|expired)\b', text))
    active = any(row.get('code') in {'1', '2', '3', '4', '5'} for row in statuses) or bool(re.search(r'\b(active|eligible)\b', text))
    reported = 'CONFLICT' if active and inactive else 'INACTIVE' if inactive else 'ACTIVE' if active else 'UNKNOWN'
    bounds = [payload.get('planDateInformation') or {},
              ((payload.get('dependent') or payload.get('subscriber') or {}).get('dates') or {})]
    if len(payload.get('plans') or []) == 1:
        plan = payload['plans'][0]
        bounds.extend([plan.get('dates') or {}, plan.get('planDateInformation') or {}])
    starts, ends = [], []
    def iso(value):
        value = str(value)
        return date.fromisoformat(f'{value[:4]}-{value[4:6]}-{value[6:]}' if re.fullmatch(r'\d{8}', value) else value).isoformat()
    try:
        for bound in bounds:
            for key, value in bound.items():
                if not value or key not in {'planBegin', 'planEnd', 'eligibilityBegin', 'eligibilityEnd', 'plan', 'eligibility', 'policyEffective', 'policyExpiration'}:
                    continue
                if isinstance(value, dict):
                    start, end = value.get('start'), value.get('end')
                elif re.fullmatch(r'\d{8}-\d{8}', str(value)):
                    start, end = str(value).split('-')
                else:
                    start = value if key.endswith(('Begin', 'Effective')) else None
                    end = value if key.endswith(('End', 'Expiration')) else None
                if start:
                    starts.append(iso(start))
                if end:
                    ends.append(iso(end))
        start, end = max(starts, default=None), min(ends, default=None)
        state = reported
        if start and end and start > end:
            # An inconsistent date window is not evidence of an active status.
            # Preserve an explicit inactive result when no active row exists.
            state = 'INACTIVE' if reported == 'INACTIVE' else 'CONFLICT'
        elif state != 'CONFLICT' and service_date:
            if start and service_date < start:
                state = 'FUTURE'
            elif end and service_date > end:
                state = 'EXPIRED'
        if eligibility_errors(payload):
            state = 'UNKNOWN'
        return {'status': state, 'reported_status': reported, 'start': start, 'end': end}
    except (ValueError, TypeError):
        return {'status': 'UNKNOWN', 'reported_status': reported, 'start': None, 'end': None}



def _provider_participation(note: str, provider_npi: str | None = None) -> bool:
    return bool(provider_npi and (
        re.search(r"(?:^|[.!?]\s+)Our records indicate the provider ID you entered is participating in this patient's network\.(?:\s|$)", note, re.I)
        or re.fullmatch(r'Provider is in[ -]network based on NPI ID provided in request\.?', note.strip(), re.I)))


def financial_source_errors(rows: list[dict]) -> list[dict]:
    """Validate numeric evidence without imposing charge ceilings on plan limitations."""
    source_errors = []
    for row in rows:
        for field in ('benefitAmount', 'benefitPercent', 'percent'):
            value = row.get(field)
            if value is None or value == '':
                continue
            try:
                number = Decimal(str(value))
                # General plan limits can be many millions of dollars. They are
                # still limitations for review, not invalid deductible/copay amounts.
                bounded_amount = field == 'benefitAmount' and row.get('code') not in {'F', 'Y'}
                invalid = (not number.is_finite() or number < 0
                           or field != 'benefitAmount' and number > 100
                           or bounded_amount and number > 1000000)
            except Exception:
                invalid = True
            if invalid:
                source_errors.append({'path': row['evidence_path'] + '.' + field,
                    'kind': 'invalid_financial_value',
                    'message': 'Invalid financial evidence: the payer returned an invalid amount or percentage. Verify the source before collection.'})
    return source_errors
