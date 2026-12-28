"""Current clinical intent and clinic-authorized procedure candidates."""
from __future__ import annotations

import re

from app.insurance import botox_review, cpt_policy, cpt_rules


def current_reason(reason: str) -> str:
    """Ignore tentative or historical clauses when choosing planned procedures."""
    return "; ".join(clause.strip() for clause in re.split(r"[.;\n]", reason)
                     if clause.strip() and not re.search(
                         r"\b(?:possible|consider\w*|discuss\w*|prior|previous|history of|review|past|no planned|not planned|after prior|post[ -]?(?:injection|botox|emg))\b",
                         clause, re.I))


_BOTOX = re.compile(r"\b(?:botox|btx|onabotulinumtoxin\w*|xeomin|incobotulinumtoxin\w*|botulinum toxin|chemodenerv\w*)\b", re.I)
_PROCEDURES = {
    "botulinum_toxin": ("Chemodenervation", ("64611", "64612", "64615", "64616", "64642")),
    "pain_management": ("Planned pain procedure", ("20552", "20553", "64405")),
    "dbs": ("Deep brain stimulation device service", ("95970", "95983", "95984")),
    "skin_biopsy": ("Planned skin biopsy", ("11104", "11105")),
    "eeg": ("Planned EEG", ("95724", "95812", "95816")),
    "unspecified_injection": ("Planned injection", ()),
}


def intent(reason: str) -> str | None:
    text = current_reason(reason)
    if _BOTOX.search(text) and botox_review.is_botox_visit({"reason": text}) and not re.search(r"\b(?:consult\w*|evaluat\w*)\s+(?:for|about)\s+(?:botox|btx|botulinum toxin)\b", text, re.I):
        return "botulinum_toxin"
    if re.search(r"\b(?:trigger point injection\w*|greater occipital nerve block\w*)\b", text, re.I):
        return "pain_management"
    if re.search(r"\b(?:dbs|deep brain stimulation)\b", text, re.I) and re.search(
            r"\b(?:device check|battery check|interrogat\w*|analy\w*|program\w*)\b", text, re.I):
        return "dbs"
    if re.search(r"\b(?:punch skin biopsy|skin punch biopsy)\b", text, re.I):
        return "skin_biopsy"
    if re.search(r"\b(?:eeg|electroencephalogram)\b", text, re.I):
        return "eeg"
    if re.search(r"\b(?:injection|injecting)\b", text, re.I) and not re.search(
            r"\b(?:consult|consultation|evaluation|assessment|follow[ -]?up after|without|no)\b", text, re.I):
        return "unspecified_injection"
    return None


def drug_supply(reason: str) -> str | None:
    """Require the planned medication's documented supply arrangement."""
    text = current_reason(reason)
    external = re.search(r"\b(?:patient supplies|patient supplied|specialty pharmacy supplies|specialty pharmacy supplied|procedure only|drug supplied separately|patient brings)\b", text, re.I)
    clinic = re.search(r"\b(?:clinic supplies|clinic supplied|clinic stock|buy and bill|supplied by (?:the )?clinic)\b", text, re.I)
    return "external" if external and not clinic else "clinic" if clinic and not external else None


def documented_drug(reason: str) -> tuple[str, int | None] | None:
    """Use only a named drug product and its explicitly stated dose."""
    text = current_reason(reason)
    brands = {"J0585": r"\b(?:botox|onabotulinumtoxin\w*)\b",
              "J0588": r"\b(?:xeomin|incobotulinumtoxin\w*)\b"}
    matches = [code for code, pattern in brands.items() if re.search(pattern, text, re.I)]
    if len(matches) != 1:
        return None
    dose = re.findall(r"(?<![\d.])(\d{1,5})\s*(?:units?|U)\b", text, re.I)
    if len(dose) != 1 or re.search(r"\b(?:up to|between|or|range)\b|\d\s*[-–]\s*\d", text, re.I):
        return matches[0], None
    value = int(dose[0])
    return matches[0], value if 1 <= value <= 10000 else None


def _procedure(reason: str, family: str, history: list[dict] | None) -> str | None:
    text = current_reason(reason)
    if family == "botulinum_toxin":
        found = botox_review.planning_procedure({"reason": text}, {})
        if found:
            return found
        if re.search(r"\bcervical dystonia\b|\bchemodenervation of (?:the )?neck\b", text, re.I):
            return "64616"
        if re.search(r"\b(?:sialorrhea|salivary gland injection\w*)\b", text, re.I):
            return "64611"
        if re.search(r"\b(?:repeat|next|another|repeated)\b", text, re.I):
            return botox_review.planning_procedure({"reason": text}, {"recent_completed_appointments": history or []})
    elif family == "pain_management" and re.search(r"\btrigger point injection\w*\b", text, re.I):
        pattern = r"\b(\d{1,2}|" + "|".join(cpt_rules._COUNT_WORDS) + r")\s+muscles?\b"
        counts = set()
        for match in re.finditer(pattern, text, re.I):
            if re.search(r"\b(?:at least|up to|between|approximately|about|or|to)\s*$|[-–]\s*$", text[:match.start()], re.I):
                continue
            value = match[1].lower()
            counts.add(int(value) if value.isdigit() else cpt_rules._COUNT_WORDS[value])
        if len(counts) == 1:
            count = next(iter(counts))
            if count > 0:
                return "20552" if count <= 2 else "20553"
    elif family == "dbs":
        if re.search(r"\b(?:device check|battery check|interrogat\w*|analy\w*)\b", text, re.I) and not re.search(r"\bprogram\w*\b", text, re.I):
            return "95970"
        if re.search(r"\b(?:reprogram\w*|program\w*)\b", text, re.I) and re.search(r"\b15\s*(?:minutes?|min)\b", text, re.I):
            return "95983"
    elif family == "eeg":
        if re.search(r"\b(?:ambulatory|continuous|long[ -]?term|video|sleep|asleep|overnight|hours?|hrs?|days?)\b", text, re.I):
            return None
        minutes = re.findall(r"\b(\d{1,3})\s*(?:min(?:ute)?s?)\b", text, re.I)
        if len(minutes) != 1:
            return None
        duration = int(minutes[0])
        if 41 <= duration <= 60:
            return "95812"
        if 20 <= duration <= 40 and re.search(r"\bawake\b", text, re.I) and re.search(r"\bdrowsy\b", text, re.I):
            return "95816"
    elif family == "skin_biopsy":
        return "11104" if re.search(r"\b(?:one|single|1)\s+(?:lesion|site)\b", text, re.I) else None
    return None


def _candidate(code: str, reason: str) -> dict:
    return {"code": code, "description": f"CPT {code}" if not code.startswith("J") else f"HCPCS {code}", "reason": reason}


def propose(reason: str, policy: dict | None, history: list[dict] | None = None) -> tuple[dict, dict] | None:
    family = intent(reason)
    if family is None or policy is None:
        return None
    label, supported = _PROCEDURES[family]
    configured = set((policy.get("families") or {}).get(family, supported))
    options = [code for code in supported if code in configured and cpt_policy.allowed(policy, code)]
    explicit = cpt_rules.planned_cpt_codes(reason) & set(options)
    procedure = next(iter(explicit)) if len(explicit) == 1 else _procedure(reason, family, history) if not explicit else None
    selected = [{"code": procedure, "units": 1}] if procedure in options else []
    question = {
        "botulinum_toxin": "Which area or condition is the planned injection treating?",
        "pain_management": "Which injection or nerve block is planned, and how many muscles if it is a trigger-point injection?",
        "dbs": "Is device analysis or programming planned, and how much programming time?",
        "skin_biopsy": "How many biopsy sites are planned?",
        "eeg": "Which EEG type and duration are planned?",
        "unspecified_injection": "What injection or treatment is planned, including site and medication?",
    }[family] if not selected else ""
    if family == "eeg" and not selected and re.search(r"\b(?:min(?:ute)?s?)\b", reason, re.I):
        question = "Is the recording awake and drowsy, asleep, or a longer monitoring study?"
    groups = [{"label": label, "description": "Choose the exact planned procedure; final coding follows care performed.",
               "selection_mode": "single", "codes": [_candidate(code, "Clinic procedure inventory; confirm the applicable planned service.") for code in options]}]
    if family == "botulinum_toxin":
        drug, supply = documented_drug(reason), drug_supply(reason)
        if supply != "external":
            if drug and cpt_policy.allowed(policy, drug[0], automatic=False):
                code, units = drug
                if units and selected:
                    selected.append({"code": code, "units": units})
                elif not units:
                    question = question or "What dose in units of the named injection medication is planned?"
                groups.append({"label": "Injection medication", "description": "Confirm the documented drug dose and supply source before pricing.",
                               "selection_mode": "single", "codes": [_candidate(code, "Named medication in the visit reason; only a documented dose may be selected automatically.")]})
                if supply is None:
                    question = question or "Will the clinic supply the injection medication, or is it supplied separately?"
            else:
                question = question or "Which injection medication and dose are planned, and who supplies it?"
    historical = bool(family == "botulinum_toxin" and procedure and not _procedure(reason, family, None))
    provisional = bool(question or historical)
    scenario = {"kind": "other", "source": "clinic_scenario" if provisional else "explicit_reason",
                "codes": selected, "question": question,
                "assumptions": ["The selected procedure is a provisional clinical cost scenario; final coding follows performed care."] if provisional else [],
                "separate_office": cpt_rules.separate_office_requested(reason), "procedure_intent": True,
                "policy_version": policy.get("version")}
    return scenario, {"groups": groups, "notes": []}


def office_recommendation(reason: str, visit_type: str, policy: dict | None) -> tuple[str, str] | None:
    """Use a specifically documented planned MDM level or qualifying E/M time."""
    text = current_reason(reason)
    levels = {"straightforward": 0, "low": 1, "moderate": 2, "high": 3}
    mdm = re.findall(r"\b(straightforward|low|moderate|high)(?:[ -]level)?\s+(?:medical decision making|MDM)\b", text, re.I)
    qualifying = re.findall(r"\b(?:total (?:physician|clinician|QHP|E/M) time|qualifying (?:E/M )?time)\s*[:=]?\s*(\d{1,3})\s*(?:minutes?|min)\b", text, re.I)
    codes = {"new": ("99202", "99203", "99204", "99205"),
             "established": ("99212", "99213", "99214", "99215")}.get(visit_type)
    if not codes:
        return None
    choices = set()
    if len(set(value.lower() for value in mdm)) == 1:
        choices.add((levels[mdm[0].lower()], "documented planned medical decision-making level"))
    if len(set(qualifying)) == 1:
        thresholds = (15, 30, 45, 60) if visit_type == "new" else (10, 20, 30, 40)
        level = max((index for index, minimum in enumerate(thresholds) if int(qualifying[0]) >= minimum), default=None)
        if level is not None:
            choices.add((level, "documented qualifying clinician time"))
    if len({level for level, _ in choices}) != 1:
        return None
    level = next(iter(choices))[0]
    code = codes[level]
    return (code, " and ".join(sorted({basis for _, basis in choices}))) if cpt_policy.allowed(policy, code) else None
