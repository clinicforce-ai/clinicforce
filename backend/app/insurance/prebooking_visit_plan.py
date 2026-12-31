"""Reason-grounded clinical planning groups for a prospective estimate."""

import re

from app.insurance import cpt_policy, cpt_rules, prebooking_clinical_plan, visit_estimate


def build(reason: str, visit_type: str, suggestions: dict, policy: dict | None = None,
         *, scenario: dict | None = None) -> dict:
    """Pair optional AI ideas with one clearly labelled office-visit planning baseline."""
    groups = []
    seen = set()
    explicit_codes = cpt_rules.planned_cpt_codes(reason)
    named_codes = cpt_policy.mentioned_codes(reason) if policy is not None else set()
    scenario_codes = {row['code']: row['units'] for row in (scenario or {}).get('codes', [])}
    outside_named_code = any(not cpt_policy.allowed(policy, code, automatic=code not in scenario_codes)
                             for code in named_codes)
    ncs = cpt_rules.documented_ncs_code(reason)
    emg = explicit_codes & cpt_rules.EMG_ADD_ONS
    emg = emg if len(emg) == 1 else set()
    explicit_procedures = {code for code in explicit_codes if cpt_rules.service_definition(code)["group"] != "visit"
                           and cpt_policy.allowed(policy, code)}
    explicit_office = {code for code in explicit_codes if cpt_rules.service_definition(code)["group"] == "visit"
                       and cpt_policy.allowed(policy, code)}
    default_codes = explicit_procedures.copy()
    if scenario and (scenario['kind'] in {'unknown', 'emg_ncs'} or scenario.get("procedure_intent")):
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
                    or code in seen or code == '99201'
                    or not cpt_policy.allowed(policy, code, automatic=not (
                        scenario and scenario.get("procedure_intent") and code.startswith("J")))):
                continue
            if outside_named_code and code not in named_codes:
                continue  # An unsupported named procedure cannot justify unrelated AI alternatives.
            if code in cpt_rules.NCS_CODES and cpt_rules.documented_ncs_code(reason) != code:
                continue
            if cpt_rules.service_definition(code)["group"] == "visit":
                continue  # The planning visit has one explicit baseline, not an unchosen E/M family.
            if code == "95724" and code not in explicit_codes and code not in scenario_codes:
                continue  # A routine EEG suggestion cannot imply multi-day video interpretation.
            seen.add(code)
            eeg = cpt_rules.EEG_DESCRIPTIONS.get(code)
            codes.append({"code": code, "label": eeg or str(candidate.get("description") or group.get("label") or "Possible service")[:160],
                          "reason": "EEG planning option" if eeg else str(candidate.get("reason") or "Possible planned service")[:500],
                          "role": "drug" if code.startswith("J") else cpt_rules.service_definition(code)["role"],
                          "service_type": visit_estimate.service_type(code, {}),
                          "selected_by_default": code in default_codes,
                          "default_units": scenario_codes.get(code, 1)})
        if group.get("codes") and not codes and all(
                isinstance(item, dict) and item.get("code") in cpt_rules.EEG_DESCRIPTIONS
                for item in group["codes"]):
            continue
        if codes and all(item["code"] in cpt_rules.EEG_DESCRIPTIONS for item in codes):
            groups.append({"label": "EEG testing", "description": "Select the planned EEG if known.",
                           "selection_mode": "single", "codes": codes})
            continue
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
                           ("One provisional level is selected. Adjust the study-count slider when the planned count is known."
                            if not scenario.get("ncs_study_count") and scenario.get("source") in {"clinic_scenario", "bedrock_provisional"}
                            else f"{scenario['ncs_study_count']} planned nerve-conduction studies. Adjust the count if the visit plan changes."
                            if scenario.get("ncs_study_count") else "The stated nerve-conduction CPT is selected. Adjust the count if the visit plan changes."
                            if ncs else "Choose the planned nerve-conduction count when known."),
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
    if emg:
        needle_choices = [code for code in sorted(cpt_rules.EMG_ADD_ONS) if cpt_policy.allowed(policy, code)]
        if needle_choices:
            groups.append({"label": "Planned needle EMG", "description":
                           "The selected needle exam is included in the estimate. Adjust it only if new information is available.",
                           "selection_mode": "single", "codes": [{"code": code,
                           "label": {"95885": "Limited needle EMG", "95886": "Complete needle EMG",
                                     "95887": "Non-limb needle EMG"}[code],
                           "reason": "Clinic-authorized needle examination alternative.",
                           "role": "diagnostic_test", "service_type": "73",
                           "selected_by_default": code in emg,
                           "default_units": scenario_codes.get(code, 1)} for code in needle_choices]})
    if not scenario or scenario["kind"] == "other" and not scenario.get("procedure_intent"):
        other_explicit = explicit_procedures - seen - cpt_rules.NCS_CODES - cpt_rules.EMG_ADD_ONS
        for code in sorted(other_explicit):
            groups.append({"label": f"Planned procedure · {code}", "description": "Explicitly requested procedure.",
                           "selection_mode": "single", "codes": [{"code": code, "label": cpt_rules.EEG_DESCRIPTIONS.get(code, f"CPT {code}"),
                           "reason": "Explicit CPT in the visit reason.", "role": cpt_rules.service_definition(code)["role"],
                           "service_type": visit_estimate.service_type(code, {}), "selected_by_default": True,
                           "default_units": 1}]})
    separate_office = cpt_rules.separate_office_requested(reason)
    include_office = bool(explicit_office or separate_office or
                          (not explicit_procedures and (not scenario or scenario["kind"] == "other" and not scenario.get("procedure_intent")))
                          or scenario and scenario["kind"] == "emg_ncs" and scenario.get("separate_office"))
    if visit_type in {"new", "established"} and include_office:
        codes = ("99202", "99203", "99204", "99205") if visit_type == "new" else ("99212", "99213", "99214", "99215")
        codes = tuple(code for code in codes if cpt_policy.allowed(policy, code))
        default_code = (policy.get('estimation_defaults') or {}).get('new_patient' if visit_type == 'new' else 'returning_patient') if policy else ("99204" if visit_type == "new" else "99213")
        office_basis = None
        if len(explicit_office) == 1 and next(iter(explicit_office)) in codes:
            default_code = next(iter(explicit_office))
            office_basis = "Explicit office CPT in the visit reason"
        elif recommendation := prebooking_clinical_plan.office_recommendation(reason, visit_type, policy):
            default_code, office_basis = recommendation
        label = "new-patient" if visit_type == "new" else "returning-patient"
        if codes:
            groups.insert(0, {"label": "Office visit included in estimate",
                          "description": "This is a starting price scenario; the final billed level may differ.",
                          "selection_mode": "single", "codes": [{"code": code,
                                     "label": "Office visit",
                                     "reason": (f"Provisional level from {office_basis}; verify the performed care."
                                                if office_basis and code == default_code else
                                                f"Planning alternative for a {label} office visit; the billed level can differ."),
                                     "role": "consultation", "service_type": "98",
                                     "selected_by_default": code == default_code,
                                     "default_units": 1} for code in codes]})
    return {"groups": groups, "notes": [str(note)[:500] for note in (suggestions.get("notes") or [])[:5]],
            "message": "ClinicForce estimated the EMG/NCS scope from the visit reason and clinic planning options."
            if scenario and scenario['kind'] == 'emg_ncs' and scenario.get("source") in {"clinic_scenario", "bedrock_provisional"} else
            "The planned EMG/NCS scope needs a clinical detail before pricing."
            if scenario and scenario['kind'] == 'emg_ncs' and scenario.get("source") == "question" else
            "ClinicForce selected the planned EMG/NCS services from the visit reason."
            if scenario and scenario['kind'] == 'emg_ncs' else
            "Describe the planned visit or testing before ClinicForce checks its price."
            if scenario and scenario['kind'] == 'unknown' else
            "ClinicForce selected the supported planned procedure. Confirm any missing clinical details before final coding."
            if scenario and scenario.get("procedure_intent") else
            "The selected office visit is a planning baseline. Confirm any additional planned services before estimating.",
            "planning": {key: value for key, value in scenario.items() if key != "procedure_intent"} if scenario else {"kind": "office", "source": "office_baseline", "question": "", "assumptions": []}}

