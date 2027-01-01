"""Rank individual cost-share rows without merging conflicting payer evidence."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from app.insurance.stedi_benefits.fields import _deductible_message, _benefit_notes, _network_indicator, _procedure, _stedi_cents, oop_plan_association, separate_supplementary_plan
from app.insurance.stedi_benefits.uhc_office import highest_tier_duplicate
from app.insurance.stedi_payers import original_medicare_271


@dataclass
class CostShareRows:
    wanted: list[tuple[int, dict[str, Any]]]
    deductible: dict[str, Any] | None
    oop: dict[str, Any] | None
    annual_deductible: dict[str, Any] | None
    annual_oop: dict[str, Any] | None
    copay: dict[str, Any] | None
    coinsurance: dict[str, Any] | None
    conflicts: dict[str, list[str]]
    oop_medical_candidate_ids: list[str]
    oop_quarantined_ids: list[str]


def _location_independent_scope(row: dict) -> str:
    """Compare benefit scope apart from the financial value and explicit POS."""
    scope = {key: value for key, value in row.items() if key not in {
        'benefitAmount', 'amount', 'benefitPercent', 'percent', 'evidence_path', 'placesOfService'}}
    for field in ('eligibilityAdditionalInformationList', 'eligibilityAdditionalInformation'):
        values = scope.pop(field, [])
        if isinstance(values, dict):
            values = [values]
        other = [value for value in values or [] if not (isinstance(value, dict)
            and value.get('codeListQualifierCode') == 'ZZ'
            and re.fullmatch(r'\d{2}', str(value.get('industryCode') or '')))]
        if other:
            scope[field] = other
    return json.dumps(scope, sort_keys=True)


def select_cost_share_rows(entries: list[dict[str, Any]], payload: dict[str, Any],
                           service_type_code: str, procedure_code: str | None,
                           accepted_networks: set[str], selected_ids: list[str] | None,
                           place_of_service: str | None = None) -> CostShareRows:
    """Prefer CPT-specific terms and preserve ambiguous rows for review."""
    wanted = []
    for row in entries:
        level = str(row.get("coverageLevel") or row.get("coverageLevelCode") or "").upper()
        network = row.get("network")
        indicator = str((network.get("indicator") or network.get("code")) if isinstance(network, dict)
                        else row.get("inPlanNetworkIndicatorCode") or row.get("inPlanNetworkIndicator") or "").upper()
        service_types = {str(value) for value in row.get("serviceTypeCodes", []) if value is not None}
        # Specific requested STC wins; general medical (30) is an allowed
        # fallback only when no specific counterpart exists.
        specificity = 3 if _procedure(row) and _procedure(row) == procedure_code else 2 if service_type_code in service_types else 1 if "30" in service_types else 0
        individual = level in {"INDIVIDUAL", "IND"} or (level in {"EMP", "EMPLOYEE_ONLY"} and not payload.get('dependent'))
        # Household service terms cover the named subscriber (and an eligible
        # child for ECH). They are not individual accumulator balances.
        shared_service_level = (level in {'FAMILY', 'FAM', 'EMPLOYEE_AND_CHILDREN', 'ECH'} or
                                level in {'EMPLOYEE_AND_SPOUSE', 'ESP'} and not payload.get('dependent'))
        shared_cost_share = row.get('code') in {'A', 'B'} and shared_service_level
        shared_service_waiver = (row.get('code') == 'F' and specificity >= 2
            and shared_service_level
            and any('Plan Ded Waived' in note for note in
                    _benefit_notes([row.get('messages'), row.get('additionalInformation')])))
        service_waiver = (not level and row.get('code') == 'C' and specificity >= 2
                          and _stedi_cents(row.get('benefitAmount')) == 0
                          and str(row.get('timeQualifierCode') or row.get('timeQualifier') or '').upper() in {'', '23', 'CALENDAR_YEAR', '22', 'SERVICE_YEAR'})
        cms_unqualified = original_medicare_271(payload) and not indicator
        if (not individual and not shared_cost_share and not shared_service_waiver and not service_waiver and not (not level and row.get("code") in {"A", "B"})) or (indicator not in accepted_networks and not cms_unqualified) or not specificity:
            continue
        wanted.append((specificity, row))
    # A CPT-specific cost share replaces a broader category cost share for
    # this CPT. Deductible and out-of-pocket accumulators remain plan-wide.
    cost_share_scope = max((score for score, row in wanted if row.get('code') in {'A', 'B'}), default=0)
    wanted = [(score, row) for score, row in wanted
              if row.get('code') not in {'A', 'B'} or score == cost_share_scope]
    conflicts: dict[str, list[str]] = {}
    supplementary_present = separate_supplementary_plan(payload)
    oop_rows = [row for _, row in wanted if row.get('code') == 'G']
    medical_oop_annual = [row for row in oop_rows if oop_plan_association(row, payload) == 'medical'
        and str(row.get('timeQualifierCode') or row.get('timeQualifier') or '').upper()
            in {'23', 'CALENDAR_YEAR', '22', 'SERVICE_YEAR', 'CONTRACT'}]
    medical_deductible_annual = [row for _, row in wanted if row.get('code') == 'C'
        and oop_plan_association(row, payload) == 'medical'
        and str(row.get('timeQualifierCode') or row.get('timeQualifier') or '').upper()
            in {'23', 'CALENDAR_YEAR', '22', 'SERVICE_YEAR'}]
    def paired_medical_remaining(row: dict) -> bool:
        if oop_plan_association(row, payload) != 'unassigned':
            return False
        notes = ' '.join(_benefit_notes([row.get('messages'), row.get('additionalInformation')])).upper()
        if re.search(r'\b(?:DENTAL|VISION|PHARMACY|PRESCRIPTION|RX|HEARING)\b', notes):
            return False
        anchors = [anchor for anchor in medical_oop_annual
            if anchor.get('plan_index') == row.get('plan_index')
            and str(anchor.get('coverageLevel') or anchor.get('coverageLevelCode') or '').upper()
                == str(row.get('coverageLevel') or row.get('coverageLevelCode') or '').upper()
            and anchor.get('serviceTypeCodes') == row.get('serviceTypeCodes')
            and anchor.get('network') == row.get('network')
            and anchor.get('inPlanNetworkIndicatorCode') == row.get('inPlanNetworkIndicatorCode')]
        return len(anchors) == 1
    oop_medical_candidate_ids = [row['evidence_path'] for row in oop_rows
                                 if oop_plan_association(row, payload) == 'medical_candidate'
                                 and str(row.get('timeQualifierCode') or row.get('timeQualifier') or '').upper()
                                     in {'23', 'CALENDAR_YEAR', '22', 'SERVICE_YEAR', 'CONTRACT', '29', 'REMAINING'}]
    oop_quarantined_ids = [row['evidence_path'] for row in oop_rows
                           if supplementary_present and oop_plan_association(row, payload) == 'unassigned'
                           and not paired_medical_remaining(row)]
    def pick(code: str, remaining: bool = False, periods: set[str] | None = None, *,
             plan_wide: bool = False, label: str) -> dict[str, Any] | None:
        periods = {'29', 'REMAINING'} if remaining else periods
        matches = [(specificity, row) for specificity, row in wanted if str(row.get("code") or "").upper() == code and (periods is None or str(row.get("timeQualifierCode") or row.get("timeQualifier") or "").upper() in periods)]
        if plan_wide:
            matches = [(score, row) for score, row in matches if not _procedure(row) and '30' in (row.get('serviceTypeCodes') or [])]
        if label in {'oop_annual', 'oop_remaining'} and supplementary_present:
            matches = [(score, row) for score, row in matches
                       if oop_plan_association(row, payload) == 'medical'
                       or label == 'oop_remaining' and paired_medical_remaining(row)]
        if label in {'deductible_annual', 'deductible_remaining'} and supplementary_present:
            matches = [(score, row) for score, row in matches if
                       _procedure(row) or '30' not in (row.get('serviceTypeCodes') or [])
                       or oop_plan_association(row, payload) == 'medical'
                       or label == 'deductible_remaining' and any(
                           anchor.get('plan_index') == row.get('plan_index')
                           and anchor.get('coverageLevel') == row.get('coverageLevel')
                           and anchor.get('serviceTypeCodes') == row.get('serviceTypeCodes')
                           and anchor.get('network') == row.get('network')
                           for anchor in medical_deductible_annual)]
        if label == 'deductible_annual':
            matches = [(score, row) for score, row in matches
                       if not _tier_specific_deductible_anchors(row, matches)]
        if not matches:
            return None
        if selected_ids is not None and code in {"A", "B"}:
            matches = [(score, row) for score, row in matches if row["evidence_path"] in selected_ids]
            if not matches:
                return None
        best = max(score for score, _ in matches)
        selected = [row for score, row in matches if score == best]
        if code in {'A', 'B'} or code == 'G' and remaining:
            # A tier-specific cost share takes precedence over a row covering
            # both network tiers for the same service.
            tier = ({'Y', 'YES', 'IN_NETWORK'} if 'IN_NETWORK' in accepted_networks
                    else {'N', 'NO', 'OUT_OF_NETWORK'})
            scoped = [row for row in selected if _network_indicator(row) in tier]
            if scoped:
                selected = scoped
        if code in {'A', 'B'}:
            # A family-level service term applies when no individual row has
            # the same service specificity and provider network tier.
            member_rows = [row for row in selected if str(
                row.get('coverageLevel') or row.get('coverageLevelCode') or '').upper()
                in {'INDIVIDUAL', 'IND'}]
            if member_rows:
                selected = member_rows
            if place_of_service:
                # A payer can report a general default and an explicit
                # encounter benefit for the same service. The explicit POS
                # wins only when all other scope conditions agree.
                scoped = {_location_independent_scope(row) for row in selected if any(
                    str(pos.get('code')) == place_of_service
                    for pos in row.get('placesOfService') or [] if isinstance(pos, dict))}
                selected = [row for row in selected if row.get('placesOfService') or
                            _location_independent_scope(row) not in scoped]
        # Compare every source field, including unmodelled restrictions. Only
        # evidence location differs for an actual duplicate.
        # Authorization metadata is evaluated separately for the selected
        # service; it does not change an otherwise identical copay or share.
        nonfinancial = {'authOrCertIndicator', 'priorAuthIndicator'} if code in {'A', 'B'} else set()
        # A plain SPECIALIST label does not change an otherwise identical
        # generic office term; conditional messages still remain distinct.
        if code in {'A', 'B'} and all(
                not row.get('messages') or row['messages'] == ['SPECIALIST'] for row in selected):
            nonfinancial.add('messages')
        if code in {'A', 'B'} and highest_tier_duplicate(payload, selected):
            nonfinancial.add('messages')
        if code == 'G' and all(
                [note.strip().upper() for note in _benefit_notes(row.get('messages'))]
                in (['AGGREGATE'], ['TOTAL MAXIMUM AGGREGATE']) for row in selected):
            # BlueCard can repeat one medical accumulator under these two
            # labels. The amount, tier, dates and all other fields must agree.
            nonfinancial.add('messages')
        if code == 'G' and all(
                [note.strip().upper() for note in _benefit_notes(row.get('messages'))]
                in ([], ['PHY VISIT - SPECIALIST']) for row in selected):
            nonfinancial.add('messages')
        if code in {'C', 'G'} and len(selected) > 1 and all(
                [note.strip().upper() for note in _benefit_notes(row.get('messages'))]
                in (['EPO NETWORK'], ['PAR NETWORK']) for row in selected):
            # Equal medical accumulators repeated for these two subnetworks
            # describe the same usable balance. Keep different amounts or
            # other restrictions distinct in the signature check below.
            nonfinancial.add('messages')
        # A fully unqualified benefit already establishes the applicable
        # term. An additional provider-only row with exactly the same terms
        # corroborates it, even if the named provider cannot be identified.
        # Retain different amounts, plan, provider-only restrictions without
        # a general anchor, and non-provider entities as independent evidence.
        if (code in {'A', 'B'} and any(not row.get('relatedEntities') for row in selected)
                and all(all(isinstance(entity, dict) and entity.get('type') == 'PROVIDER'
                            for entity in row.get('relatedEntities') or []) for row in selected)):
            nonfinancial.add('relatedEntities')
            selected.sort(key=lambda row: bool(row.get('relatedEntities')))
        signatures = {json.dumps({k: v for k, v in row.items()
                                  if k != 'evidence_path' and k not in nonfinancial}, sort_keys=True)
                      for row in selected}
        if len(signatures) != 1:
            conflicts[label] = [row['evidence_path'] for row in selected]
            return None
        return {**selected[0], 'evidence_paths': [row['evidence_path'] for row in selected]}
    deductible = pick("C", True, label='deductible_remaining')
    oop = pick("G", True, label='oop_remaining')
    annual_deductible = pick('C', periods={'23', 'CALENDAR_YEAR', '22', 'SERVICE_YEAR'},
                             plan_wide=True, label='deductible_annual')
    annual_oop = pick('G', periods={'23', 'CALENDAR_YEAR', '22', 'SERVICE_YEAR', 'CONTRACT'},
                      plan_wide=True, label='oop_annual')
    copay = pick("B", label='copay')
    coinsurance = pick("A", label='coinsurance')
    return CostShareRows(wanted, deductible, oop, annual_deductible, annual_oop, copay, coinsurance,
                         conflicts, oop_medical_candidate_ids, oop_quarantined_ids)



def _deductible_uncertain_message(note: str) -> bool:
    """Recognize applicability uncertainty without treating it as a waiver."""
    text = note.strip().rstrip('.').casefold()
    return bool(re.fullmatch(
        r'(?:deductible (?:(?:is )?not always applicable(?: to (?:this|the) (?:service|benefit))?|may (?:not )?apply|'
        r'may or may not apply|(?:may|may not) be applicable|might (?:not )?apply|may be waived|'
        r'not applicable to all services|does not apply to all services|may apply to some services)|'
        r'not all services (?:are )?subject to deductible)', text))


def _tier_specific_deductible_anchors(row: dict, wanted: list[tuple[int, dict]]) -> list[dict]:
    """A numeric combined-tier zero is not a service waiver over separate tier balances."""
    if (row.get('code') != 'C' or set(row.get('serviceTypeCodes') or []) != {'30'} or _procedure(row)
            or _network_indicator(row) not in {'W', 'IN_AND_OUT_OF_NETWORK'}
            or _stedi_cents(row.get('benefitAmount')) != 0
            or _benefit_notes([row.get('messages'), row.get('additionalInformation')])):
        return []
    periods = {'23': 'calendar_year', 'CALENDAR_YEAR': 'calendar_year',
               '22': 'service_year', 'SERVICE_YEAR': 'service_year'}
    period = periods.get(str(row.get('timeQualifierCode') or row.get('timeQualifier') or '').upper())
    index = row.get('plan_index')
    name = row.get('planCoverage') or row.get('planCoverageDescription')
    level = str(row.get('coverageLevelCode') or row.get('coverageLevel') or '').upper()
    if not period or not (type(index) is int or name) or not level:
        return []
    return [candidate for _, candidate in wanted if candidate.get('code') == 'C'
            and set(candidate.get('serviceTypeCodes') or []) == {'30'} and not _procedure(candidate)
            and candidate.get('plan_index') == index
            and (candidate.get('planCoverage') or candidate.get('planCoverageDescription')) == name
            and str(candidate.get('coverageLevelCode') or candidate.get('coverageLevel') or '').upper() == level
            and periods.get(str(candidate.get('timeQualifierCode') or candidate.get('timeQualifier') or '').upper()) == period
            and _network_indicator(candidate) in {'Y', 'YES', 'IN_NETWORK', 'N', 'NO', 'OUT_OF_NETWORK'}
            and (_stedi_cents(candidate.get('benefitAmount')) or 0) > 0
            and not _benefit_notes([candidate.get('messages'), candidate.get('additionalInformation')])]


def blanket_family_deductible_rows(entries, payload, accepted_networks):
    """Carry the payer's explicit medical family-wide applicability statement separately from balances."""
    supplementary = separate_supplementary_plan(payload)
    return [(1, row) for row in entries if row.get('code') == 'C'
            and str(row.get('coverageLevelCode') or row.get('coverageLevel') or '').upper() in {'FAMILY', 'FAM'}
            and set(row.get('serviceTypeCodes') or []) == {'30'} and not _procedure(row)
            and _network_indicator(row) in accepted_networks
            and (not supplementary or oop_plan_association(row, payload) == 'medical')
            and any(note.strip().rstrip('.').casefold() == 'deductible applies to all benefits unless otherwise indicated'
                    for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]))]


def deductible_applicability_signals(wanted, copay, coinsurance, procedure_code, service_type_code, office):
    """Resolve explicit applicability and uncertain conditions at their applicable scope."""
    waived_rows = [row for _, row in wanted if office and row.get('code') == 'F' and any(
        re.fullmatch(r'(?:Specialist Visit or Evaluation|(?:Specialist )?Office Visit)/Plan Ded Waived', note.strip(), re.I)
        for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]))]
    from app.insurance.stedi_benefits.diagnostic_scope import deductible_statement
    deductible_signals = [(False, row) for row in waived_rows]
    for specificity, row in wanted:
        if specificity >= 2:
            deductible_signals.extend((value, row) for value in deductible_statement(row, procedure_code))
    uncertain_deductible_rows = []
    for specificity, row in wanted:
        period = str(row.get('timeQualifierCode') or row.get('timeQualifier') or '').upper()
        amount = _stedi_cents(row.get('benefitAmount')) if row.get('code') == 'C' else None
        tier_anchors = _tier_specific_deductible_anchors(row, wanted)
        if tier_anchors:
            # The selected tier has its own annual deductible. Keep the combined
            # accumulator in reported evidence but don't turn it into a waiver.
            # A narrower explicit service waiver or requirement still wins.
            if service_type_code != '30':
                uncertain_deductible_rows.extend([row, *tier_anchors])
            continue
        # A zero remaining balance means met, never waived. General positive
        # accumulators do not prove that today's service uses the deductible.
        if amount is not None and (specificity >= 2 or amount == 0) and (period in {'', '23', 'CALENDAR_YEAR', '22', 'SERVICE_YEAR'}
                or specificity >= 2 and amount > 0 and period in {'29', 'REMAINING'}):
            deductible_signals.append((amount > 0, row))
        if row.get('evidence_path') in {x.get('evidence_path') for x in (copay, coinsurance) if x} or row.get('code') == 'C':
            for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')]):
                for label in note.split(';'):
                    applies = _deductible_message(label)
                    blanket = (label.strip().rstrip('.').casefold() == 'deductible applies to all benefits unless otherwise indicated'
                               and set(row.get('serviceTypeCodes') or []) == {'30'} and not _procedure(row))
                    if applies is not None and (row.get('code') != 'C' or specificity >= 2 or blanket):
                        deductible_signals.append((applies, row))
                    elif _deductible_uncertain_message(label):
                        uncertain_deductible_rows.append(row)
    def applicability_scope(row):
        if procedure_code and _procedure(row) == procedure_code:
            return 3
        if service_type_code != "30" and service_type_code in (row.get("serviceTypeCodes") or []):
            return 2
        return 1
    uncertain_scope = max((applicability_scope(row) for row in uncertain_deductible_rows), default=0)
    best_scope = max((applicability_scope(row) for _, row in deductible_signals), default=0)
    conditional_deductible = uncertain_scope > 0 and uncertain_scope >= best_scope
    if deductible_signals:
        # A procedure-specific waiver/requirement has a narrower scope than
        # plan-wide or generic-service deductibles. Preserve disagreements at
        # the same applicable scope instead of manufacturing cross-scope ones.
        deductible_signals = [(value, row) for value, row in deductible_signals if applicability_scope(row) == best_scope]
    deductible_values = {value for value, _ in deductible_signals}
    uncertain_ids = [row["evidence_path"] for row in uncertain_deductible_rows
                     if applicability_scope(row) == uncertain_scope and conditional_deductible]
    return deductible_signals, deductible_values, conditional_deductible, uncertain_ids


def documented_cost_share_order(copay: dict | None, coinsurance: dict | None) -> dict:
    labels = {note.casefold().strip().rstrip('.') for row in (copay, coinsurance) if row
              for note in _benefit_notes([row.get("messages"), row.get("additionalInformation")])}
    first = bool(labels & {"copay before deductible", "copay applies before deductible"})
    last = bool(labels & {"copay after deductible", "copay applies after deductible"})
    return {"cost_share_sequence": "copay_first" if first and not last else "deductible_first" if last and not first else None,
            "cost_share_sequence_conflict": first and last,
            "cumulative_cost_share": bool(labels & {"copay plus coinsurance", "both copay and coinsurance apply"})}



def network_tier_applies(row: dict, tier: int) -> bool:
    labels = " ".join(_benefit_notes([row.get("messages"), row.get("additionalInformation")]))
    exclusions = {int(value) for value in re.findall(r"\bnon[ -]?(?:network )?tier[ -]([1-9])\b", labels, re.I)}
    labels = re.sub(r"\bnon[ -]?(?:network )?tier[ -][1-9]\b", "", labels, flags=re.I)
    inclusions = {int(value) for value in re.findall(r"\b(?:network )?tier[ -]([1-9])\b", labels, re.I)}
    return tier not in exclusions and (not inclusions or inclusions == {tier})



def applicable_raw_conflict(payload: dict, service: str, procedure: str | None,
                            accepted_networks: set, service_date: str | None) -> bool:
    from app.insurance.stedi_benefits.status import dated_rows

    rows = payload.get("_prebooking_raw_conflicts") or []
    if service_date:
        rows, _ = dated_rows(payload, rows, service_date)
    return any(_network_indicator(row) in accepted_networks
               and (_procedure(row) == procedure if _procedure(row) else
                    bool({service, "30"} & set(row.get("serviceTypeCodes") or [])))
               for row in rows)


def copay_limit_relation(rows):
    """Recognize explicit payer statements about which OOP bucket counts copays."""
    labels = {note.strip().rstrip('.').casefold() for row in rows for note in _benefit_notes([row.get('messages'), row.get('additionalInformation')])}
    bucket = r"(?:general (?:medical )?)?(?:oop|out[ -]of[ -]pocket)(?: max(?:imum)?)?"
    included = any(re.search(rf"\bcopays? (?:included in|counts? toward) {bucket}$", label) for label in labels)
    excluded = any(re.search(rf"\bcopays? (?:not included in|excluded from|does not count toward) {bucket}$", label) for label in labels)
    return 'included' if included and not excluded else 'excluded' if excluded and not included else None
