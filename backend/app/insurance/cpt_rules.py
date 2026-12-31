"""Classify planned services and validate clinician-selected code groups."""
import re

from app.insurance.golden import GoldenCaseError


EMG_ADD_ONS = {'95885', '95886', '95887'}
STANDALONE_EMG_CODES = {'95860', '95861', '95862', '95863', '95864', '95867', '95868', '95869', '95870'}
EMG_CODES = EMG_ADD_ONS | STANDALONE_EMG_CODES
NCS_CODES = {str(code) for code in range(95907, 95914)}
NCS_STUDY_RANGES = {
    '95907': '1–2', '95908': '3–4', '95909': '5–6', '95910': '7–8',
    '95911': '9–10', '95912': '11–12', '95913': '13 or more',
}


NMCT_ROUTINE_OFFICE_CODES = frozenset({'99203', '99204', '99213', '99214'})


def nmct_routine_office(codes: set[str], benefits: dict, plans: list) -> bool:
    """An HMO designation anywhere in the visit's plan evidence takes precedence."""
    if not codes or not codes <= NMCT_ROUTINE_OFFICE_CODES or benefits.get('active') is not True:
        return False
    details = benefits.get('plan_details') or {}
    names = [*plans, *(details.get('names') or []), *(details.get('network_names') or []),
             details.get('identified_product'), details.get('plan_type')]
    return not details.get('medicare_hmo_evidence') and not any(
        re.search(r'\bHMO\b|health maintenance organization', str(name or ''), re.I)
        for name in names)


def right_arm_study_preview(inputs: dict) -> bool:
    """An editable estimate for an uncoded new visit, independent of an order."""
    return bool(inputs.get('visit_type') == 'new'
                and inputs.get('emg_required') is None and not inputs.get('diagnoses')
                and not any(row.get('service_status') == 'scheduled' for row in inputs.get('lines') or [])
                and re.fullmatch(
                    r'(?:reason:\s*)?(?:(?:right|rt|r)\.?\s+(?:arm|upper extremity)|rue)'
                    r'\s+(?:numbness|tingling|paresthesias?)',
                    str(inputs.get('appointment_reason') or inputs.get('reason') or '').strip(), re.I))


def new_patient_office_fallback(reason: str, scheduled: list, emg: bool,
                                choices: list[dict], by_code: dict) -> tuple | None:
    """Keep one provisional E/M when an uncoded clinical reason names a new visit."""
    if scheduled or emg or choices or '99203' not in by_code:
        return None
    label = re.search(r'\bnew\s+(?:patient|pt)\s+(?:evaluat\w*|consult\w*|assessment|visit)\b', reason, re.I)
    if not label or not (reason[:label.start()] + reason[label.end():]).strip(' ;,-'):
        return None
    return ([{'code': '99203', 'units': 1}],
            'Provisional new-patient office consultation for cost planning.', 'appointment',
            ['CPT 99203 is a starting estimate; confirm new-patient status and documented medical decision making or qualifying time before billing.'])


def tia_cta_office_scenario(inputs: dict, choices: list[dict], scheduled_office: list[dict], available: dict) -> bool:
    """Use moderate E/M only for the established TIA and planned CTA cost scenario."""
    return (inputs.get('visit_type') == 'established' and not scheduled_office and '99214' in available
            and re.search(r'\b(?:transient cerebral ischemia|TIA)\b', str(inputs.get('reason') or ''), re.I)
            and any(row['code'] in {'70496', '70498'} for row in choices)
            and any(row['code'] == '99213' for row in choices))


def planned_cpt_codes(reason: str) -> set[str]:
    """Recognize planned codes with or without a CPT prefix, excluding tentative or past care."""
    found = set()
    for clause in re.split(r'[.;\n]', reason):
        codes = re.findall(r'\b\d{5}\b', clause)
        if not codes or re.search(r'\b(?:possible|consider|history|prior|previous|past)\b',
                                  clause[:clause.find(codes[0])], re.I):
            continue
        explicit = (re.search(r'\bCPT(?:\s+codes?)?\b', clause, re.I)
                    or re.fullmatch(r'\s*\d{5}(?:\s*(?:[,/&+]|\band\b)\s*\d{5})*\s*(?:(?:plus|and)\s+(?:a\s+)?separate\s+(?:office visit|consultation|evaluation))?\s*', clause, re.I)
                    or re.search(r'\b(?:planned|scheduled|procedure|perform\w*|EMG|NCS)\b',
                                 clause[:clause.find(codes[0])], re.I))
        if explicit:
            found.update(codes)
    return found



def separate_office_requested(reason: str) -> bool:
    """Recognize a stated assessment separate from the planned testing."""
    return bool(re.search(r"\b(?:separate|also|plus)\b.{0,35}\b(?:consult\w*|evaluat\w*|office visit)\b",
                          reason, re.I))

_COUNT_WORDS = dict(zip(
    "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split(),
    range(1, 21)))


def diagnostic_scenario(lines: list[dict]) -> bool:
    """A testing plan can include one separately selected office evaluation."""
    codes = [line["code"] for line in lines]
    tests = NCS_CODES | EMG_ADD_ONS
    return bool(set(codes) & tests) and len([code for code in codes if code not in tests]) <= 1 and all(
        code in tests or service_definition(code)["family"] == "office_consultation" for code in codes)


def combined_diagnostic_scenario(lines: list[dict]) -> bool:
    return diagnostic_scenario(lines) and any(
        service_definition(line["code"])["family"] == "office_consultation" for line in lines)


def ncs_code_for_study_count(count: int) -> str | None:
    """One NCS CPT level per encounter; the count never becomes billing units."""
    return str(95907 + min((count - 1) // 2, 6)) if type(count) is int and count > 0 else None


_COUNT_TOKEN = r"(?:\d{1,2}|" + "|".join(_COUNT_WORDS) + r")"
_UNCERTAIN_COUNT = r"\b(?:possible|consider|history|prior|previous|up to|at least|about|approximately|between|no|not|without|if)\b"


def documented_ncs_study_counts(reason: str) -> set[int]:
    """Extract stated study counts independently of limb, needle or unit quantities."""
    result = set()
    pattern = rf"\b({_COUNT_TOKEN})\s+(?:nerve[ -]?conduction|ncs)\s+stud(?:y|ies)\b"
    for clause in re.split(r"[.;\n]", reason):
        for match in re.finditer(pattern, clause, re.I):
            before = clause[:match.start()]
            if re.search(_UNCERTAIN_COUNT, before, re.I) or re.search(r"\b(?:to|or)\s*$|[-–]\s*$", before, re.I):
                continue
            value = match[1].lower()
            count = int(value) if value.isdigit() else _COUNT_WORDS[value]
            if count > 0:
                result.add(count)
    return result


def documented_ncs_choices(reason: str) -> set[str]:
    """Recognize exact current study counts and explicitly planned nerve codes."""
    return (planned_cpt_codes(reason) & NCS_CODES) | {
        ncs_code_for_study_count(count) for count in documented_ncs_study_counts(reason)}


def documented_ncs_code(reason: str) -> str | None:
    """Use one stated study-count level or explicit planned CPT."""
    codes = documented_ncs_choices(reason)
    return next(iter(codes)) if len(codes) == 1 else None


# Versioned clinical planning metadata. This classifies services; it never
# supplies a payer benefit, covered status, allowance, or billable quantity.
SERVICE_CATALOGUE_VERSION = 6
EEG_DESCRIPTIONS = {
    '95724': 'Long-term video EEG · over 60 through 84 hours · professional interpretation',
    '95812': 'Extended EEG · 41–60 minutes',
    '95816': 'Routine EEG · awake and drowsy',
}
SERVICE_FAMILIES = {
    'eeg': {'codes': set(EEG_DESCRIPTIONS), 'group': 'other', 'role': 'diagnostic_test',
            'service_type': '98', 'exact_cpt_only': True, 'benefit_service_types': ('98',),
            'candidate_descriptions': EEG_DESCRIPTIONS},
    'office_consultation': {'codes': {str(n) for n in (*range(99202, 99206), *range(99212, 99216))},
                            'group': 'visit', 'role': 'consultation', 'service_type': '98'},
    'nerve_conduction': {'codes': NCS_CODES, 'group': 'nerve', 'role': 'diagnostic_test', 'service_type': '73'},
    'needle_emg': {'codes': EMG_ADD_ONS, 'group': 'muscle', 'role': 'diagnostic_test', 'service_type': '73'},
    'standalone_emg': {'codes': STANDALONE_EMG_CODES, 'group': 'muscle', 'role': 'diagnostic_test', 'service_type': '73'},
    'pelvis_mri': {'codes': {'72195'}, 'group': 'imaging', 'role': 'diagnostic_test', 'service_type': '62'},
    'ct_angiography': {'codes': {'70496', '70498', '71275', '72191'}, 'group': 'other',
                      'role': 'diagnostic_test', 'service_type': '62'},
    'diagnostic_procedure': {'codes': {'11104', '11105', '62270', '62328'},
                             'group': 'other', 'role': 'procedure', 'service_type': '2'},
    'dbs_analysis': {'codes': {'95970'}, 'group': 'other', 'role': 'procedure',
                     'service_type': '98', 'exact_cpt_only': True},
    'dbs_programming': {'codes': {'95983', '95984'}, 'group': 'other', 'role': 'procedure',
                        'service_type': '98', 'exact_cpt_only': True},
    'botulinum_drug': {'codes': {'J0585'}, 'group': 'other', 'role': 'drug',
                       'service_type': None, 'associated_families': ('chemodenervation',),
                       'brand': 'Botox', 'eligibility_service_types': ('1',),
                       'benefit_service_types': ('1',),
                       'candidate_descriptions': {'J0585': 'Botox drug · proposed HCPCS units; confirm dose and supply'}},
    'chemodenervation': {'codes': {'64612', '64615'}, 'group': 'other', 'role': 'procedure',
                         'service_type': None, 'eligibility_service_types': ('2',),
                         'benefit_service_types': ('1', '2'),
                         'candidate_descriptions': {
                             '64612': 'Facial chemodenervation candidate · confirm anatomy',
                             '64615': 'Head and neck chemodenervation candidate · confirm anatomy'}},
}


def service_definition(code: str) -> dict:
    """Return catalogue classification without inferring clinical approval."""
    for family, definition in SERVICE_FAMILIES.items():
        if code in definition['codes']:
            return {**definition, 'family': family, 'catalogue_version': SERVICE_CATALOGUE_VERSION}
    return {'family': 'uncategorized', 'group': 'other', 'role': 'procedure',
            'service_type': None, 'catalogue_version': SERVICE_CATALOGUE_VERSION}


def benefit_category_compatible(code: str, category: str, *, procedure_specific: bool = False) -> bool:
    """A broad STC must describe this service; an exact procedure row can be narrower."""
    definition = service_definition(code)
    allowed = definition.get('benefit_service_types')
    return bool(category) and (procedure_specific or not definition.get('exact_cpt_only')
                               and (not allowed or category in allowed))


def service_selection_issues(codes: list[str]) -> list[str]:
    # CPT add-on definitions, independent of the clinic or payer. These checks
    # validate the planned bundle, not whether the payer covers the procedure.
    selected = set(codes)
    issues = []
    if '99201' in selected:
        issues.append('CPT 99201 was deleted in 2021. Choose a current new-patient office level (99202–99205).')
    if '95900' in selected:
        issues.append('CPT 95900 was deleted in 2013. Choose one current nerve-conduction study-count code (95907–95913).')
    if '92084' in selected:
        issues.append('CPT 92084 is not a supported 2026 visual-field code. Confirm the intended service and code; visual-field examination codes are 92081–92083.')
    if selected & EMG_ADD_ONS and not selected & NCS_CODES:
        issues.append('Add the anticipated nerve-conduction service (95907–95913) for these EMG add-ons. Choose its level from the planned study count; the add-ons alone are not a complete visit estimate.')
    if selected & STANDALONE_EMG_CODES and selected & NCS_CODES:
        issues.append('Use 95885–95887 for same-day needle EMG with nerve-conduction testing; 95860–95864 and 95867–95870 are standalone EMG codes.')
    if sum(code in NCS_CODES for code in codes) > 1:
        issues.append('Choose one nerve-conduction level (95907–95913) for the total planned study count, rather than adding alternative levels together.')
    if '95984' in selected and '95983' not in selected:
        issues.append('DBS programming add-on 95984 requires the first programming service 95983.')
    if '95970' in selected and selected & {'95983', '95984'}:
        issues.append('Choose DBS analysis without programming or DBS programming for the same device encounter.')
    return issues


def dbs_plan_issue(codes: list[str], inputs: dict) -> str | None:
    context = ' '.join(str(inputs.get(key) or '') for key in ('reason', 'appointment_type'))
    if '95971' in codes and re.search(r'\b(?:DBS|deep brain stimulation)\b', context, re.I):
        return 'CPT 95971 is for simple spinal cord or peripheral nerve programming, not DBS; confirm 95983 and documented programming time.'
    analysis = re.search(r'\b(?:interrogat\w*|analy\w*|device check|battery check)\b', context, re.I)
    programming = re.search(r'\b(?:reprogram\w*|program\w*)\b', context, re.I)
    additional = re.search(r'\b(?:additional\s+15|(?:[3-9]\d|\d{3,})\s*(?:minutes?|min))\b', context, re.I)
    if ('95970' in codes and (not analysis or programming)
            or set(codes) & {'95983', '95984'} and not programming
            or '95984' in codes and not additional):
        return 'DBS device service and programming time must be explicitly planned.'
    return None


def mark_saved_dbs_issue(result: dict, inputs: dict) -> None:
    """Flag old saved DBS estimates that selected the peripheral code."""
    codes = [row.get('code') for row in result.get('codes') or []]
    if '95971' not in codes or not (issue := dbs_plan_issue(codes, inputs)):
        return
    price = result.get('price_range') or {}
    price['service_issues'] = list(dict.fromkeys([*(price.get('service_issues') or []), issue]))
    price['complete'] = False
    result['price_range'] = price


def visit_selection_issues(codes: list[str], inputs: dict) -> list[str]:
    """Validate selected codes against both combinations and booked service."""
    issue = dbs_plan_issue(codes, inputs) if '95971' in codes else None
    return [*service_selection_issues(codes), *([issue] if issue else [])]


def dbs_planning_note(reason: str, codes: list[str]) -> str | None:
    if re.search(r'\b(?:DBS|deep brain stimulation)\b', reason, re.I) and not set(codes) & {'95970', '95983', '95984'}:
        return ('DBS means deep brain stimulation. Consider 95970 for documented device analysis without programming, '
                'or 95983 and 95984 for documented programming time; none is established by a follow-up label alone.')
    return None


def grouped_candidates(suggestions: dict, rates: list[dict], *, allow_unpriced: bool = False) -> tuple[list, list]:
    if not isinstance(suggestions, dict) or not isinstance(suggestions.get("groups"), list):
        raise GoldenCaseError("The suggested code grouping could not be read. Generate suggestions again.")
    allowed = {line["code"]: line for line in rates}
    lines, groups, seen = [], [], set()
    for entry in suggestions.get("groups", []):
        if not isinstance(entry, dict) or entry.get("selection_mode") not in {"single", "multiple"}:
            raise GoldenCaseError("The suggested code grouping could not be read. Generate suggestions again.")
        group_id = str(entry.get("id", ""))[:80]
        if not group_id or any(group["id"] == group_id for group in groups):
            raise GoldenCaseError("The suggested code groups are ambiguous. Generate suggestions again.")
        group_codes = []
        if not isinstance(entry.get("codes"), list):
            raise GoldenCaseError("The suggested code list could not be read. Generate suggestions again.")
        for candidate in entry["codes"]:
            if not isinstance(candidate, dict):
                continue
            code = str(candidate.get("code", "")).upper()
            reason = str(candidate.get("reason", "")).strip()
            if code not in allowed and allow_unpriced and re.fullmatch(r"(?:\d{5}|[A-Z]\d{4}|\d{4}[A-Z])", code):
                allowed[code] = {"code": code, "description": str(candidate.get("description") or code)[:240],
                                 "charge": None, "cash_cents": None, "service_status": "scheduled"}
            if code not in allowed or code in seen or not reason:
                continue
            seen.add(code)
            group_codes.append(code)
            lines.append({**allowed[code], "group_id": group_id, "recommendation_reason": reason[:1000],
                          "requires_quantity": candidate.get("requires_quantity") is True,
                          "unit_label": str(candidate.get("unit_label") or "service")[:80],
                          "selected": False, "confirmed": False, "available": True, "suggested_by": "ClinicForce"})
        if group_codes:
            dependencies = entry.get("requires_groups", [])
            if not isinstance(dependencies, list) or any(not isinstance(key, str) for key in dependencies):
                raise GoldenCaseError("The suggested companion-code relationship could not be read. Try again.")
            groups.append({"id": group_id, "label": str(entry.get("label") or "Suggested services")[:160],
                           "category": str(entry.get("category") or "other"),
                           "selection_mode": "single" if entry.get("category") == "visit" else entry["selection_mode"], "description": str(entry.get("description") or "")[:2000],
                           "requires_groups": dependencies, "codes": group_codes})
    ids = {group["id"] for group in groups}
    for group in groups:
        if set(group["requires_groups"]) - (ids - {group["id"]}):
            raise GoldenCaseError("A suggested companion service is missing from the uploaded schedule. Review the schedule and retry.")
    groups.sort(key=lambda group: group["category"] != "visit")
    return lines, groups


def validate_selection(codes: list[str], groups: list[dict], lines: list[dict], quantities: dict[str, int]) -> None:
    selected = set(codes)
    if len(selected) != len(codes) or set(quantities) - selected:
        raise GoldenCaseError("Choose each code once and provide quantities only for selected codes.")
    active_groups = {group["id"] for group in groups if selected.intersection(group["codes"])}
    visit_codes = {code for group in groups if group.get("category") == "visit" for code in group["codes"]}
    if len(selected.intersection(visit_codes)) > 1:
        raise GoldenCaseError("Choose one alternative for the anticipated office visit, not multiple complexity levels.")
    for group in groups:
        if group["id"] not in active_groups:
            continue
        if group["selection_mode"] == "single" and len(selected.intersection(group["codes"])) > 1:
            raise GoldenCaseError(f"Choose one alternative in {group['label']}.")
        missing = set(group.get("requires_groups", [])) - active_groups
        if missing:
            labels = [item["label"] for item in groups if item["id"] in missing]
            raise GoldenCaseError(f"{group['label']} needs a companion selection: {', '.join(labels)}.")
    for line in lines:
        if line["code"] not in selected:
            continue
        quantity = quantities.get(line["code"])
        if line.get("requires_quantity") and quantity is None:
            raise GoldenCaseError(f"Confirm the number of {line.get('unit_label', 'units')} for {line['code']}; units cannot be guessed.")
        if quantity is not None and (type(quantity) is not int or not 1 <= quantity <= 10000):
            raise GoldenCaseError("Quantities must be whole numbers between 1 and 10000.")
