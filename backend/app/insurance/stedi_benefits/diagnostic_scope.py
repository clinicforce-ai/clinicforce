"""Distinguish diagnostic medical tests from office visits, labs and imaging."""
from __future__ import annotations

import re

from app.insurance import cpt_rules
from app.insurance.stedi_benefits.fields import _benefit_notes, _deductible_message, _procedure


_LABELS = {
    "eeg": r"(?:diagnostic )?(?:EEG|electroencephalogra(?:m|phy))(?: tests?| studies)?",
    "nerve_conduction": r"(?:NCS|nerve conduction(?: studies| tests)?)",
    "needle_emg": r"(?:EMG|electromyography|needle EMG)",
    "standalone_emg": r"(?:EMG|electromyography|needle EMG)",
}
_MEDICAL = r"diagnostic medical (?:tests?|procedures?|services?)"
_SETTING = r"(?:\s*[-–,/]\s*professional)?"
_FINANCIAL = {"A", "B", "C", "F", "G", "I", "status", "1", "6", "7", "8"}


def label_matches(label: str, code: str) -> bool:
    family = cpt_rules.service_definition(code)["family"]
    pattern = _LABELS.get(family)
    return bool(pattern and re.fullmatch(rf"(?:{pattern}|{_MEDICAL}){_SETTING}", label.strip(), re.I))


def _labels(row: dict) -> list[str]:
    return [part.strip() for note in _benefit_notes([row.get("messages"), row.get("additionalInformation")])
            for part in re.split(r"[;|]", note) if part.strip()]


def diagnostic_row(row: dict, code: str) -> bool:
    """A named medical service is required when a category is shared with another service."""
    if (_procedure(row) or row.get("code") not in _FINANCIAL
            or not set(row.get("serviceTypeCodes") or []) & {"73", "98"}
            or row.get("diagnosis") or row.get("quantity")):
        return False
    labels = _labels(row)
    return any(label_matches(x, code) for x in labels) and all(
        label_matches(x, code) or _deductible_message(x) is not None or x.casefold() == "professional"
        for x in labels)


def office_exclusion(row: dict) -> bool:
    """Keep diagnostic-only cost sharing away from the office visit."""
    return row.get("code") in {"A", "B", "C", "F"} and any(
        re.fullmatch(rf"(?:{_MEDICAL}|{'|'.join(_LABELS.values())}){_SETTING}", label, re.I)
               for label in _labels(row))


def applicable_rows(rows: list[dict], code: str, category: str) -> tuple[list[dict], str]:
    """Prefer the returned diagnostic medical category over a shared office category."""
    if cpt_rules.service_definition(code)["family"] not in _LABELS:
        return rows, category
    named = [r for r in rows if diagnostic_row(r, code)]
    if (not any(_procedure(r) == code for r in rows)
            and any("73" in r.get("serviceTypeCodes", []) for r in named)):
        category = "73"
    if category == "73" and cpt_rules.service_definition(code)["family"] == "eeg":
        rows = [r for r in rows if _procedure(r) or "73" not in r.get("serviceTypeCodes", [])
                or r in named or r.get("code") in {"6", "7", "8", "I"}]
    return rows, category


def deductible_statement(row: dict, code: str | None) -> list[bool]:
    if (not code or row.get("code") != "F" or row.get("benefitAmount") is not None
            or row.get("benefitPercent") is not None or row.get("percent") is not None
            or not diagnostic_row(row, code)):
        return []
    return [signal for label in _labels(row) if (signal := _deductible_message(label)) is not None]
