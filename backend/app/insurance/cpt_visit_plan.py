"""Validate model proposals and apply clinic new-visit planning defaults."""
import re

from app.insurance import cpt_policy, cpt_rules, visit_estimate


class _InvalidVisitPlan(ValueError):
    pass


def _valid_visit_plan(proposal: dict, by_code: dict, inputs: dict,
                      policy: dict | None = None) -> list[dict]:
    candidate = proposal.get('services')
    if not isinstance(candidate, list) or not candidate or len(candidate) > 12:
        raise _InvalidVisitPlan('For a booked EMG/NCS visit, choose one provisional nerve-study level and an applicable needle EMG add-on from the supplied allowed codes.' if visit_estimate.is_emg_visit(inputs) else 'No supported plan')
    candidate = [item for item in candidate if not isinstance(item, dict) or item.get('code') != '95900']
    codes = [item.get('code') for item in candidate if isinstance(item, dict)]
    if (not candidate or len(codes) != len(candidate)
            or any(not isinstance(code, str) or code not in by_code or code.startswith('J') for code in codes)
            or len(set(codes)) != len(codes)):
        raise _InvalidVisitPlan('Unsupported plan code')
    if visit_estimate.is_emg_visit(inputs) and not any(code in cpt_rules.NCS_CODES | cpt_rules.EMG_CODES for code in codes):
        raise _InvalidVisitPlan('A booked EMG/NCS appointment requires a diagnostic testing proposal.')
    if issues := cpt_rules.service_selection_issues(codes):
        raise _InvalidVisitPlan(issues[0])
    if policy is not None and any(not cpt_policy.allowed(policy, code) for code in codes):
        raise _InvalidVisitPlan('Clinic policy does not authorize this automatic code.')
    if issue := cpt_rules.dbs_plan_issue(codes, inputs):
        raise _InvalidVisitPlan(issue)
    if sum(visit_estimate.clinical_group(code) == 'visit' for code in codes) > 1:
        raise _InvalidVisitPlan('Choose one office visit level.')
    if any(type(item.get('units')) is not int or not 1 <= item['units'] <= (4 if item['code'] in {'95885', '95886'} else 1) for item in candidate):
        raise _InvalidVisitPlan('Unsupported quantity')
    if sum(item['units'] for item in candidate if item['code'] in {'95885', '95886'}) > 4:
        raise _InvalidVisitPlan('Overlapping limb scope')
    if (re.search(r'\b(?:bilateral|both)\s+(?:hands?|arms?|upper\s+extremit(?:y|ies))\b',
                  str(inputs.get('reason') or ''), re.I)
            and any(item['code'] == '95886' and item['units'] != 2 for item in candidate)):
        raise _InvalidVisitPlan('A complete needle EMG proposal for both upper extremities needs 95886 × 2.')
    if any((inputs.get('visit_type') == 'new' and code in {str(n) for n in range(99212, 99216)}) or
           (inputs.get('visit_type') == 'established' and code in {str(n) for n in range(99202, 99206)}) for code in codes):
        raise _InvalidVisitPlan('Wrong patient status')
    return candidate


def new_office_preview(inputs: dict, policy: dict, by_code: dict, choices: list[dict],
                       basis: str, method: str, baseline: dict, arm_preview: bool) -> tuple:
    """Keep one editable study pair only for a qualifying right-arm cost scenario."""
    default = (policy or {}).get('estimation_defaults', {}).get('new_patient')
    sensory_complaint = re.fullmatch(
        r'(?:right|left|rt|lt|r|l)?\s*(?:arm|hand|leg|foot|upper extremity|lower extremity)'
        r'\s+(?:numbness|tingling|paresthesias?)',
        str(inputs.get('appointment_reason') or inputs.get('reason') or '').strip(), re.I)
    if arm_preview:
        studies = [row for row in choices if row['code'] in cpt_rules.NCS_CODES]
        needle = [row for row in choices if row['code'] in {'95885', '95886'}]
        if (method == 'llm' and len(studies) == len(needle) == 1
                and needle[0]['units'] == 1 and default in by_code
                and default in {'99202', '99203', '99204', '99205'}):
            choices = [{'code': default, 'units': 1}, *studies, *needle]
            basis = 'Provisional office visit and one-arm EMG/NCS estimate. Confirm planned testing before billing.'
            baseline['kind'] = 'emg_ncs'
            baseline['assumptions'] = [
                f'Office level {default} is the clinic planning default. Confirm MDM or time before billing.',
                f"Assumes {cpt_rules.NCS_STUDY_RANGES[studies[0]['code']]} nerve studies and one "
                f"{'complete' if needle[0]['code'] == '95886' else 'limited'} needle examination. "
                'Adjust the study count or remove testing if the clinician does not plan it.']
        else:
            choices = [row for row in choices if visit_estimate.clinical_group(row['code']) == 'visit']
    if (inputs.get('visit_type') == 'new'
            and sensory_complaint and not inputs.get('diagnoses')
            and default in by_code and default in {'99202', '99203', '99204', '99205'}
            and (not choices or method == 'llm' and len(choices) == 1
                 and choices[0]['code'] in {'99202', '99203', '99204', '99205'})):
        choices = [{'code': default, 'units': 1}]
        basis, method = 'Clinic new-patient office planning default for an undifferentiated sensory complaint.', 'appointment'
        baseline['assumptions'] = [
            f'CPT {default} is provisional. Confirm the documented medical decision making or qualifying time before billing.']
    return choices, basis, method
