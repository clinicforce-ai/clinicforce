"""Interpret explicit QMB status within the payer's member benefit period."""
from __future__ import annotations

import re

from app.insurance.stedi_benefits.fields import _benefit_notes, _dates_apply, _stedi_entries

QMB_TYPES = {"QM", "QUALIFIED_MEDICARE_BENEFICIARY"}
_NEGATIVE = re.compile(r"\b(?:not|no|non[- ]?)\s+(?:a\s+)?(?:qualified medicare beneficiary|QMB)\b|\bQMB\s*(?:STATUS)?\s*[:=]\s*(?:NO|N|NOT QMB|INACTIVE)\b", re.I)
_UNCERTAIN = re.compile(r"\b(?:verify|confirm|unknown|unavailable|may be|might be|if eligible|if QMB)\b", re.I)


def reported(row: dict) -> bool:
    if str(row.get("insuranceTypeCode") or row.get("insuranceType") or "").upper() in QMB_TYPES:
        return True
    return any(re.search(r"\b(?:qualified medicare beneficiary|QMB)\b", note, re.I)
               and not _NEGATIVE.search(note) and not _UNCERTAIN.search(note)
               for note in _benefit_notes([row.get("messages"), row.get("additionalInformation")]))


def period_applies(row: dict, day: str) -> bool:
    # CMS HETS reports QMB enrollment in EB04=QM with DTP290 (COB period).
    # Apply that enrollment window alongside the usual benefit/plan dates.
    if not day:
        return False
    try:
        for dates in (row.get("dates") or {}, row.get("benefitsDateInformation") or {}):
            if not isinstance(dates, dict) or not _dates_apply(dates, day):
                return False
            if dates.get("coordinationOfBenefits") and not _dates_apply({"eligibility": dates["coordinationOfBenefits"]}, day):
                return False
    except (ValueError, TypeError):
        return False
    return True


def current_ids(payload: dict, day: str) -> list[str]:
    return [row["evidence_path"] for row in _stedi_entries(payload) if reported(row) and period_applies(row, day)]


def explicit_clearance_ids(payload: dict, day: str) -> list[str]:
    return [row["evidence_path"] for row in _stedi_entries(payload) if period_applies(row, day)
            and any(re.fullmatch(r"(?:QMB STATUS[: ]+(?:NOT QMB|NO|N)|NOT (?:A )?QUALIFIED MEDICARE BENEFICIARY)[.]?", note.strip(), re.I)
                    for note in _benefit_notes([row.get("messages"), row.get("additionalInformation")]))]
