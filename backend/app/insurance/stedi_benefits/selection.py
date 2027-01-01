"""Select the applicable service and provider network rows from a Stedi 271."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.insurance.stedi_benefits.fields import (
    _benefit_notes, _dates_apply, _network_indicator, _procedure,
    _provider_participation, _stedi_entries, coverage_kind, plan_details,
)
from app.insurance.cpt_rules import EEG_DESCRIPTIONS, EMG_ADD_ONS, NCS_CODES, STANDALONE_EMG_CODES
from app.insurance.provider_specialty import office_role
from app.insurance.stedi_payers import original_medicare_271
from app.insurance.stedi_benefits.diagnosis import applicability
from app.insurance.stedi_benefits import diagnostic_scope
from app.insurance.stedi_benefits.uhc_office import ma_specialist_office_priority


_WALMART_PREMIER = 'WALMART NATIONAL OFFERINGS PREMIER PPO PLAN FAMILY'
_WALMART_TELEHEALTH_NOTE = 'DOCTOR ON DEMAND BY INCLUDED HEALTH TELEHEALTH VISITS ARE PAID AT 100%.'


def office_authorization_ids(entries: list[dict], network_indicators: set[str], procedure_code: str | None,
                             pos: str | None, specialties: list[str]) -> list[str]:
    """Keep explicit authorization on an applicable, named professional office benefit."""
    if pos != '11' or not re.fullmatch(r'992(?:0[2-5]|1[2-5])', procedure_code or ''):
        return []
    role = office_role(specialties)
    role_label = {'specialist': r'SPECIALIST(?: (?:OFFICE )?VISIT(?: OR EVALUATION)?)?',
                  'primary_care': r'(?:PCP|PRIMARY CARE)(?: (?:OFFICE )?VISIT(?: OR EVALUATION)?)?'}.get(role)
    office_label = r'(?:PHYSICIAN )?OFFICE VISIT(?:\s*-\s*PROFESSIONAL)?'
    named_scope = rf'{office_label}|(?:PHYSICIAN OFFICE VISIT |PHY VISIT\s*-\s*)?{role_label}' if role_label else office_label
    return [row['evidence_path'] for row in entries
            if row.get('code') in {'1', 'A', 'B'} and not _procedure(row)
            and {'98', 'BY', 'BQ'}.intersection(row.get('serviceTypeCodes') or [])
            and _network_indicator(row) in network_indicators
            and (not row.get('placesOfService') or any(str(location.get('code')) == pos
                for location in row['placesOfService'] if isinstance(location, dict)))
            and str(row.get('authOrCertIndicator') or row.get('priorAuthIndicator') or '').upper() in {'Y', 'REQUIRED'}
            and len(labels := {note.strip() for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')])}) == 1
            and re.fullmatch(named_scope, next(iter(labels)), re.I)]


def _walmart_premier_office_row(row: dict) -> dict:
    """Remove the 2026 product-wide vendor note from the specialist office row."""
    if (row.get('code') in {'A', 'B'} and '98' in (row.get('serviceTypeCodes') or [])
            and not _procedure(row) and _network_indicator(row) in {'Y', 'YES', 'IN_NETWORK'}
            and {note.strip().upper() for note in _benefit_notes(
                [row.get('messages'), row.get('additionalInformation')])}
            == {'SPECIALIST', _WALMART_TELEHEALTH_NOTE}):
        return {**row, 'messages': ['SPECIALIST OFFICE VISIT'], 'additionalInformation': None}
    return row


@dataclass
class BenefitRows:
    entries: list[dict[str, Any]]
    service_type_code: str
    excluded_service_ids: list[str]
    office: bool
    priorities: list[str]
    selected_tier: str
    accepted_networks: set[str]
    network_conflict: bool
    provider_rows: list[dict[str, Any]]
    negative_provider_ids: list[str]
    diagnosis_unverified_ids: list[str]
    diagnosis_rejected_ids: list[str]


def _specialist_office_copays(rows: list[dict]) -> list[dict]:
    """Prefer a named specialist copay over the same schedule's generic office copay."""
    def scope(row):
        return {key: value for key, value in row.items()
                if key not in {'messages', 'amount', 'benefitAmount', 'evidence_path'}}

    def labeled(row, pattern):
        return (row.get('code') == 'B' and row.get('serviceTypeCodes') == ['98']
                and not _procedure(row) and row.get('placesOfService') == [{'code': '11'}]
                and len(notes := _benefit_notes([row.get('messages'), row.get('additionalInformation')])) == 1
                and re.fullmatch(pattern, notes[0].strip(), re.I))

    specialist = [scope(row) for row in rows if labeled(row, r'SPECIALIST OFFICE VISIT|PHYSICIAN OFFICE VISIT SPECIALIST')]
    return [row for row in rows if not (labeled(row, r'(?:PHYSICIAN )?OFFICE VISIT') and scope(row) in specialist)]


def _matches_shared_category(row: dict, code: str) -> bool:
    """STC 98 alone cannot establish EEG terms or transfer EEG terms to an office visit."""
    if _procedure(row) or '98' not in (row.get('serviceTypeCodes') or []):
        return True
    notes = _benefit_notes([row.get('messages'), row.get('additionalInformation')])
    labelled = any(re.search(r'\b(?:EEG|electroencephal\w*)\b', note, re.I) for note in notes)
    if code not in EEG_DESCRIPTIONS:
        return not labelled and not diagnostic_scope.office_exclusion(row)
    if row.get('code') not in {'1', 'A', 'B', 'C', 'G', 'F', 'status'}:
        return True
    return diagnostic_scope.diagnostic_row(row, code)


def select_benefit_rows(payload: dict[str, Any], service_type_code: str,
                        provider_network_verified: bool, *, provider_out_of_network_verified: bool = False,
                        procedure_code: str | None,
                        office_visit: bool = False,
                        service_date: str | None, selected_ids: list[str] | None,
                        office_service_types: list[str] | None,
                        place_of_service: str | None, visit_context: dict | None,
                        provider_npi: str | None,
                        provider_specialties: list[str] | None = None, include_all_accumulator_tiers: bool = False) -> BenefitRows:
    """Apply service, location, date and provider-specific network evidence."""
    entries = [row for row in _stedi_entries(payload) if coverage_kind(row, payload) != 'supplementary']
    tier = (visit_context or {}).get("verified_network_tier")
    if type(tier) is int:
        from app.insurance.stedi_benefits.terms import network_tier_applies

        entries = [row for row in entries if row.get("code") not in {"A", "B", "C", "G"} or network_tier_applies(row, tier)]
    priorities = office_service_types or ['98', 'BY', '1']
    excluded_service_ids = []
    if place_of_service:
        # Office and telehealth terms can share STC 98 but are different benefits.
        entries = [row for row in entries if not row.get('placesOfService') or
                   any(str(pos.get('code') or '') == place_of_service for pos in row['placesOfService'] if isinstance(pos, dict))]
    office = office_visit or procedure_code in {str(n) for n in (*range(99202, 99206), *range(99212, 99216))}
    if procedure_code:
        entries, service_type_code = diagnostic_scope.applicable_rows(entries, procedure_code, service_type_code)
    if procedure_code in EEG_DESCRIPTIONS or office:
        entries = [row for row in entries if _matches_shared_category(row, procedure_code)]
    diagnostic = procedure_code in NCS_CODES | EMG_ADD_ONS | STANDALONE_EMG_CODES
    if diagnostic:
        # An office-only plan accumulator does not establish diagnostic terms.
        entries = [row for row in entries if _procedure(row) or not (
            row.get('code') in {'A', 'B', 'C', 'G'}
            and (labels := [part.strip() for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')])
                           for part in note.split(';') if part.strip()])
            and all(re.fullmatch(r'(?:office visit|specialist visit or evaluation|primary care visit or evaluation)(?:\s*-\s*professional)?',
                                  label, re.I) for label in labels))]
        # Sleep studies and radiology share STC 73 with EMG. Their presence
        # must not prevent use of an explicitly labelled diagnostic benefit.
        entries = [row for row in entries if _procedure(row) or not (
            (labels := _benefit_notes([row.get('messages'), row.get('additionalInformation')]))
            and any(re.search(r'\b(?:sleep stud(?:y|ies)|x[ -]?ray|imaging|radiology|laboratory|lab)\b', note, re.I)
                    for note in labels)
            and not any(re.search(r'\b(?:nerve conduction|electrodiagnostic|diagnostic medical(?: procedure)?|EMG|NCS)\b', note, re.I)
                        for note in labels))]
    if diagnostic and service_type_code == '73' and not any('73' in (row.get('serviceTypeCodes') or []) and row.get('code') in {'A', 'B'} for row in entries):
        # Some plans return diagnostic procedure terms under 98. Require that
        # description; an office-only copay is not an EMG benefit.
        diagnostic_rows = [row for row in entries if '98' in (row.get('serviceTypeCodes') or [])
            and any(re.search(r'\bdiagnostic medical(?: procedure)?\b', note, re.I)
                    for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]))]
        if diagnostic_rows:
            service_type_code = '98'
            entries = [row for row in entries if '98' not in (row.get('serviceTypeCodes') or []) or row in diagnostic_rows]
    if office:
        # Part A hospital coverage cannot establish another payer or cost share for a physician office visit.
        entries = [row for row in entries if row.get('insuranceType') != 'MEDICARE_PART_A']
    variable = payload.get('_prebooking_variable_practitioner_copay') or {}
    if (office and (visit_context or {}).get('prebooking') and place_of_service == '11'
            and (office_role(provider_specialties or []) == 'specialist' or variable.get('provider_role') == 'specialist')
            and variable.get('npi') == provider_npi
            and variable.get('service_date') == service_date and variable.get('row_id')):
        # This exact office-practitioner response is already verified against
        # the original 270 and the payer's documented raw quantity protocol.
        from app.insurance.prebooking_variable_copay import superseded_office_row
        exact = next((row for row in entries if row.get('evidence_path') == variable['row_id']), None)
        if exact:
            rejected = [row for row in entries if superseded_office_row(row, exact)]
            excluded_service_ids.extend(row['evidence_path'] for row in rejected)
            entries = [{**row, '_prebooking_exact_practitioner': True} if row is exact else row for row in entries if row not in rejected]
            priorities = ['BY', *[stc for stc in priorities if stc != 'BY']]
    # Choice Plus labels its specialist physician-office copay "Provider Role
    # OTHER" under BY. The generic 98 schedule includes other provider roles.
    if (office and place_of_service == '10' and str(payload.get('payerId') or '') in {'87726', 'KMQTZ'}
            and [re.sub(r'[^a-z]', '', name.casefold()) for name in plan_details(payload)['names']] == ['choiceplus']
            and office_role(provider_specialties or []) == 'specialist' and 'BQ' in priorities
            and any(row.get('code') == 'B' and 'BY' in (row.get('serviceTypeCodes') or [])
                    and _network_indicator(row) in {'Y', 'YES', 'IN_NETWORK', 'W', 'IN_AND_OUT_OF_NETWORK'}
                    and any(re.fullmatch(r'provider role other', note.strip(), re.I)
                            for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]))
                    for row in entries)):
        priorities = ['BY', *[stc for stc in priorities if stc != 'BY']]
    if (office and place_of_service == '11' and provider_network_verified
            and office_role(provider_specialties or []) == 'specialist'
            and ma_specialist_office_priority(payload, entries)):
        priorities = ['BY', *[stc for stc in priorities if stc != 'BY']]
    if office and place_of_service == '11':
        # STC 98 is broad: a specialist telemedicine or ABA copay is not the
        # in-person office copay, even when the payer omits POS on that row.
        role = ' '.join(str(value).casefold() for value in (provider_specialties or []))
        office_provider_role = office_role(provider_specialties or [])
        if (office_provider_role == 'specialist' and (service_date or '').startswith('2026-')
                and str(payload.get('payerId') or '') in {'84980', 'QDTRP'}
                and [name.upper() for name in plan_details(payload)['names']] == [_WALMART_PREMIER]):
            entries = [_walmart_premier_office_row(row) for row in entries]
        if office_provider_role:
            opposite = 'PCP' if office_provider_role == 'specialist' else 'Specialist'
            entries = [row for row in entries if row.get('code') not in {'A', 'B', 'C', 'F'} or not any(
                re.fullmatch(r'(?:physician office visit )?' + opposite, note.strip(), re.I)
                for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]))]
        named_roles = {
            'nurse practitioners': r'\b(?:nurse practitioner|np|aprn)\b',
            'ob/gyn': r'\b(?:ob/?gyn|obstetric|gynecolog)\b',
            'dermatologist': r'\bdermatolog',
        }
        matched_label = next((label for label, matching_role in named_roles.items()
                              if re.search(matching_role, role, re.I)), None)
        def other_office_service(row: dict) -> bool:
            if _procedure(row):
                return False
            clauses = [part.strip() for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')])
                       for part in note.split(';') if part.strip()]
            if (row.get('code') == 'B' and '98' in (row.get('serviceTypeCodes') or [])
                    and _network_indicator(row) in {'N', 'NO', 'OUT_OF_NETWORK'}
                    and office_provider_role == 'specialist'
                    and any(re.fullmatch(r'office visits?, (?:PCP|primary care)', clause, re.I)
                            for clause in clauses)
                    and all(re.fullmatch(
                        r'deductible waived|office visits?, (?:.+\b)?(?:PCP|primary care)'
                        r'|(?:[a-z -]+, )?office copay (?:PCP|primary care)'
                        r'|(?:telemedicine|telehealth) services, (?:PCP|primary care|specialist)', clause, re.I)
                        for clause in clauses)):
                return True
            for label, matching_role in named_roles.items():
                if any(re.search(r'\bspecialist\s+' + re.escape(label) + r'\b', clause, re.I)
                       for clause in clauses):
                    return bool(role and not re.search(matching_role, role, re.I))
            if row.get('code') in {'A', 'B', 'C', 'F'} and clauses and all(re.search(
                    r'\b(?:freestanding rad(?:iology)? c(?:enter|tr)|comp(?:rehensive)? outpt rehab facility|outpatient hospital|ambulatory surgical center|physician office (?:lab|radiology))\b',
                    clause, re.I) for clause in clauses):
                return True
            if clauses and all(re.search(r'\b(?:onduo|well360 motion)\b', clause, re.I)
                               for clause in clauses):
                return True
            classes = [match.group(1).upper() for clause in clauses
                       if (match := re.fullmatch(r'BENEFITCLASS-(.+)', clause, re.I))]
            if classes:
                return 'BQ' not in priorities or classes != ['SPECIALIST']
            unrelated = [bool(re.fullmatch(
                r'(?:(?:teladoc\s+)?virtual\s+(?:primary care|visit)|(?:teladoc\s+)?telemedicine|telehealth|e-?visit|doctor on demand|hinge health|retail clinic|preventive (?:adult )?care)\b.*'
                r'|physician office doctor on demand not covered'
                r'|(?:prediabetes|diabetes management)\b.*\bomada health only'
                r'|applied behavior analysis\b.*|agents, drugs and/or supplies administered or obtained in connection with care',
                re.sub(r'^(?:specialist|primary care|PCP)\s+', '', clause, flags=re.I), re.I)) for clause in clauses]
            return bool(clauses and any(unrelated) and all(
                unrelated[index] or re.fullmatch(r'(?:specialist|primary care|PCP|provider role other)', clause, re.I)
                for index, clause in enumerate(clauses)))
        rejected = [row for row in entries if other_office_service(row)]
        excluded_service_ids.extend(row['evidence_path'] for row in rejected)
        entries = [row for row in entries if row not in rejected]
        if matched_label:
            named_copays = [row for row in entries if row.get('code') == 'B' and any(
                re.search(r'\bspecialist\s+' + re.escape(matched_label) + r'\b', note, re.I)
                for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]))]
            if named_copays:
                entries = [row for row in entries if row.get('code') != 'B' or row in named_copays]
    if office and selected_ids is None:
        # Diagnosis context must establish an unrelated visit. Unknown/TMJ/jaw
        # context retains the exclusion; an office CPT alone cannot disprove TMJ.
        context = visit_context or {}
        diagnoses = [str(code).upper().replace('.', '') for code in (context.get('diagnoses') or [])]
        unrelated_tmj = (bool(diagnoses) and any(not code.startswith('Z') and code != 'R69' for code in diagnoses)
            and all(re.fullmatch(r'[A-Z][0-9][A-Z0-9]{1,5}', code) for code in diagnoses)
            and not any(code.startswith(('M26', 'R6884')) for code in diagnoses)
            and not re.search(r'\b(?:TMJ|TMD|temporomandibular|jaw)\b', str(context.get('reason') or ''), re.I))
        nonpreventive_visit = (bool(diagnoses) and all(
            re.fullmatch(r'[A-Z][0-9][A-Z0-9]{1,5}', code) and not code.startswith('Z')
            for code in diagnoses) and not re.search(
                r'\b(?:preventive|screening|wellness|annual physical)\b',
                str(context.get('reason') or ''), re.I))
        def unrelated_exclusion(row: dict) -> bool:
            labels = _benefit_notes([row.get('messages'), row.get('additionalInformation')])
            return bool(unrelated_tmj and row.get('code') == 'I' and not _procedure(row) and labels
                and all(re.fullmatch(r'TMJ (?:PCP AND TMJ Specialist|Specialist AND TMJ PCP|Specialist|PCP)',
                                     label.strip(), re.I) for label in labels))
        def unrelated_preventive(row: dict) -> bool:
            labels = _benefit_notes([row.get('messages'), row.get('additionalInformation')])
            return bool(nonpreventive_visit and row.get('code') == 'C' and not _procedure(row)
                and labels and all(re.fullmatch(r'Preventive(?: - Included For Specific Services)?',
                                            label.strip(), re.I) for label in labels))
        excluded_ids = [row['evidence_path'] for row in entries
                        if unrelated_exclusion(row) or unrelated_preventive(row)]
        excluded_service_ids.extend(excluded_ids)
        entries = [row for row in entries if row['evidence_path'] not in excluded_ids]
        # Named alcohol/mental-health exceptions are conditional rows. For the
        # delegated office route, retain the unconditional specialist default
        # when eCW has no primary ICD and the visit reason does not name that
        # care; a later primary diagnosis can change the amount.
        primary_diagnosis = diagnoses[0] if diagnoses else ''
        standard_specialist = any(row.get('code') == 'B' and
            [note.strip().lower() for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')])] == ['specialist']
            for row in entries)
        delegated_default = (not primary_diagnosis and payload.get('payerId') == '81040'
            and standard_specialist and not re.search(
                r'\b(?:mental|psychiatr\w*|behavioral|alcohol|substance|addiction)\b',
                str(context.get('reason') or ''), re.I))
        if (delegated_default or (primary_diagnosis
                and re.fullmatch(r'[A-Z][0-9][A-Z0-9]{1,5}', primary_diagnosis)
                and primary_diagnosis[0] not in {'F', 'Z'})):
            exceptions = [row['evidence_path'] for row in entries if row.get('code') in {'A', 'B'}
                and any(re.fullmatch(r'Primary diagnosis in range- (?:ALCHOL|MENTAL) - (?:ALCHOL|MENTAL)', note.strip(), re.I)
                        for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]))]
            excluded_service_ids.extend(exceptions)
            entries = [row for row in entries if row['evidence_path'] not in exceptions]
        # Explicitly different services sometimes share an office STC. Retain
        # every raw row in reported_options, but exclude these from office math.
        unrelated = (r'(?:injections?|diagnostic medical procedure|diagnostic lab(?:oratory)?|laboratory|cat scan|mri|psa tests?|sleep stud(?:y|ies)|(?:diagnostic )?x[ -]?ray|acupuncture|applied behavior analysis|chemotherapy)(?:\s*-\s*professional)?'
                     r'|diagnostic/physician\s*-\s*non face to face\s*-\s*ip|diabetic education\s*-\s*office'
                     r'|(?:lifetime )?travel expenses?(?: for covered services)?(?: over| more than) \d+ miles.*')
        def other_services_only(row: dict) -> bool:
            # A shared accumulator can list office visits alongside injections
            # and lab work. Discard only a list entirely naming other services.
            labels = [label.strip() for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')])
                      for label in note.split(';') if label.strip()
                      and not re.fullmatch(r'(?:no referral required|referral not required|(?:prior )?authorization (?:not )?required)\.?', label.strip(), re.I)]
            return bool(labels) and all(re.fullmatch(unrelated, label, re.I) for label in labels)
        entries = [row for row in entries if _procedure(row) or not other_services_only(row)]
        if place_of_service == '11':
            entries = [row for row in entries if _procedure(row) or not (
                (labels := _benefit_notes([row.get('messages'), row.get('additionalInformation')]))
                and all(re.fullmatch(r'Telemedicine (?:General Medicine|Specialist) Visit', label.strip(), re.I) for label in labels))]
        if 'BQ' in priorities:
            # Keep generic and specialist rows,
            # excluding rows explicitly limited to primary care.
            entries = [row for row in entries if not (
                re.search(r'\b(?:primary care|PCP)\b', ' '.join(_benefit_notes([row.get('messages'), row.get('additionalInformation')])), re.I)
                and not re.search(r'\bspecialist\b', ' '.join(_benefit_notes([row.get('messages'), row.get('additionalInformation')])), re.I))]
            for kind in ('A', 'B'):
                specialist = [row for row in entries if row.get('code') == kind and any(
                    re.search(r'\bspecialist\b|\bprovider role other\b', note, re.I)
                    for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]))]
                if place_of_service and any(row.get('placesOfService') for row in specialist):
                    specialist = [row for row in specialist if row.get('placesOfService')]
                if specialist:
                    specialist_stcs = {stc for row in specialist for stc in row.get('serviceTypeCodes') or []}
                    entries = [row for row in entries if row.get('code') != kind or _procedure(row)
                               or row in specialist or row.get('serviceTypeCodes')
                               and set(row['serviceTypeCodes']).isdisjoint(specialist_stcs)]
        # Humana's office response can put PCP, specialist, radiology and
        # rehabilitation terms under the same STC 98 without POS on the rows.
        # The named specialist visit is the applicable in-person term for a
        # specialist; the other named services must not conflict with it.
        if (place_of_service == '11' and office_role(provider_specialties or []) == 'specialist'
                and any(row.get('code') == 'B' and '98' in (row.get('serviceTypeCodes') or [])
                        and [note.strip().upper() for note in _benefit_notes(row.get('messages'))]
                            == ['PHYSICIAN OFFICE VISIT SPECIALIST'] for row in entries)):
            other_office_labels = {'PHYSICIAN OFFICE VISIT PCP',
                                   'PHYSICIAN OFFICE VISIT FREESTANDING RAD CTR',
                                   'PHYSICIAN OFFICE VISIT COMP OUTPT REHAB FACILITY'}
            entries = [row for row in entries if row.get('code') not in {'A', 'B', 'F'}
                       or [note.strip().upper() for note in _benefit_notes(row.get('messages'))]
                           not in [[label] for label in other_office_labels]]
        if place_of_service == '11' and office_role(provider_specialties or []):
            # A returned in-person physician-office term can be accompanied by
            # other office/virtual schedules under the same category. Prefer a
            # role-specific POS 11 row within its own benefit tier and code.
            role = office_role(provider_specialties or [])
            if role == 'specialist' and re.fullmatch(r'992(?:0[2-5]|1[2-5])', procedure_code or ''):
                entries = _specialist_office_copays(entries)
            role_pattern = (r'\bspecialist\b' if role == 'specialist'
                            else r'\b(?:PCP|primary care)\b')
            unrelated_pattern = (r'\b(?:telemedicine|telehealth|virtual|walk[ -]in|retail clinic)\b|'
                                 + (r'\b(?:PCP|primary care)\b' if role == 'specialist' else r'\bspecialist\b'))
            for kind in ('A', 'B'):
                scoped = [row for row in entries if row.get('code') == kind and not _procedure(row)
                          and '98' in (row.get('serviceTypeCodes') or [])]
                explicit = [row for row in scoped if row.get('placesOfService') and any(
                    re.search(role_pattern, note, re.I) for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]))]
                named = [row for row in scoped if len(_benefit_notes([row.get('messages'), row.get('additionalInformation')])) == 1 and any(re.fullmatch(
                    r'(?:physician office visit )?(?:specialist(?: visit(?: or evaluation)?)?|primary care(?: visit)?|PCP)',
                    note.strip(), re.I) and re.search(role_pattern, note, re.I)
                    for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]))]
                matching_tiers = {_network_indicator(row) for row in explicit}
                def scoped_schedule(row):
                    return (_network_indicator(row), row.get('plan_index'), row.get('coverageLevelCode') or row.get('coverageLevel'),
                            row.get('timeQualifierCode') or row.get('timeQualifier'), row.get('placesOfService'),
                            row.get('dates'), row.get('benefitsDateInformation'))
                named_scopes = [scoped_schedule(row) for row in named]
                entries = [row for row in entries if row not in scoped or row in explicit or row in named or not (
                    _network_indicator(row) in matching_tiers and any(re.search(unrelated_pattern, note, re.I) for note in
                        _benefit_notes([row.get('messages'), row.get('additionalInformation')]))
                    or not _benefit_notes([row.get('messages'), row.get('additionalInformation')]) and
                    scoped_schedule(row) in named_scopes)]
    def relevant_service(row: dict) -> bool:
        procedure = _procedure(row)
        if procedure:
            return procedure == procedure_code
        stcs = {str(value) for value in row.get("serviceTypeCodes") or []}
        return not stcs or bool(stcs & ({*priorities, "30"} if office and selected_ids is None else {service_type_code, "30"}))
    # A benefit row names a schedule, not the provider's participation. Only
    # an explicit statement about the requesting provider can select the
    # out-of-network tier automatically. Contrary clinic evidence blocks it.
    def provider_row_in_date(row: dict) -> bool:
        if not service_date:
            return True
        plan = (payload.get('plans') or [])[row['plan_index']] if 'plan_index' in row else payload
        person_dates = (payload.get('dependent') or payload.get('subscriber') or {}).get('dates') or {}
        bounds = [person_dates, payload.get('planDateInformation') or {}, plan.get('planDateInformation') or {},
                  plan.get('dates') or {}, row.get('benefitsDateInformation') or {}, row.get('dates') or {}]
        try:
            return all(_dates_apply(bound, service_date) for bound in bounds)
        except (ValueError, TypeError):
            return False
    provider_rows = [row for row in _stedi_entries(payload) if coverage_kind(row, payload) != 'supplementary'
                     and relevant_service(row) and provider_row_in_date(row)]
    negative_provider_ids = [row['evidence_path'] for row in provider_rows if provider_npi and any(
        re.search(r'\bprovider(?: ID you entered)? is (?:not participating|not in[ -]network|non[- ]participating|out[- ]of[- ]network)\b', note, re.I)
        for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]))]
    positive_provider_ids = [row['evidence_path'] for row in provider_rows if any(
        _provider_participation(note, provider_npi)
        for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]))]
    network_conflict = bool((negative_provider_ids and (positive_provider_ids or provider_network_verified))
                            or (provider_out_of_network_verified and positive_provider_ids))
    selected_tier = 'out_of_network' if (negative_provider_ids or provider_out_of_network_verified) and not network_conflict else 'in_network'
    accepted_networks = ({'N', 'NO', 'OUT_OF_NETWORK', 'W', 'IN_AND_OUT_OF_NETWORK'} if selected_tier == 'out_of_network'
                         else {'Y', 'YES', 'IN_NETWORK', 'W', 'IN_AND_OUT_OF_NETWORK'})
    cms_unqualified = original_medicare_271(payload)
    entries = [row for row in entries if relevant_service(row)
               and (_network_indicator(row) in accepted_networks or
                    include_all_accumulator_tiers and row.get('code') in {'C', 'G'}
                    and _network_indicator(row) in {'N', 'NO', 'OUT_OF_NETWORK', 'Y', 'YES', 'IN_NETWORK'} or
                    (_network_indicator(row) == 'U' and row.get('code') == 'status') or
                    not _network_indicator(row) and (cms_unqualified or
                        row.get('code') in {'status', '1', '2', '3', '4', '5', '6', '7', '8', 'I', 'R', 'D'}))]
    diagnoses = (visit_context or {}).get("diagnoses") or []
    # Keep an unknown condition as a conditional estimate; a verified different
    # diagnosis cannot use its financial or authorization terms.
    rejected = [row["evidence_path"] for row in entries if applicability(row, diagnoses) == "mismatch"]
    entries = [row for row in entries if row["evidence_path"] not in rejected]
    unverified = [row["evidence_path"] for row in entries if applicability(row, diagnoses) == "unverified"]
    return BenefitRows(entries, service_type_code, excluded_service_ids, office,
                       priorities, selected_tier, accepted_networks, network_conflict,
                       provider_rows, negative_provider_ids, unverified, rejected)
