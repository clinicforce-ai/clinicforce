"""Exact diagnosis conditions on financial and utilization benefit rows."""
from __future__ import annotations

import re


def code(value):
    value = str(value or '').upper().replace('.', '').strip()
    return value if re.fullmatch(r'[A-Z][0-9][A-Z0-9]{1,5}', value) else None


def qualifiers(row):
    """Return exact ICD codes, and distinguish an unparsed qualifier from none."""
    value = row.get('diagnosis') if 'diagnosis' in row else row.get('diagnoses')
    if value is None:
        return None
    if not value:
        return frozenset()
    if isinstance(value, dict) and "codes" in value:
        if not isinstance(value["codes"], list):
            return frozenset()
        values = [{**item, "system": value.get("codeSystem")} for item in value["codes"] if isinstance(item, dict)]
        if len(values) != len(value["codes"]) or not values:
            return frozenset()
    else:
        values = value if isinstance(value, list) else [value]
    result = set()
    for item in values:
        if isinstance(item, dict):
            system = str(item.get('system') or item.get('qualifier') or '').upper().replace('-', '').replace('_', '')
            if system and system not in {'ICD10', 'ICD10CM', 'ABK', 'ABF', 'ABJ'}:
                return frozenset()
            item = item.get('value') or item.get('code') or item.get('diagnosisCode')
        if not (normalized := code(item)):
            return frozenset()
        result.add(normalized)
    return frozenset(result)


def applicability(row, diagnoses):
    required = qualifiers(row)
    if required is None:
        return 'unqualified'
    known = {normalized for item in diagnoses or [] if (normalized := code(item))}
    if not required or not known:
        return 'unverified'
    # Multiple ICD qualifiers can encode combined conditions; require every
    # supplied code rather than assuming an OR rule.
    if required <= known:
        return 'confirmed'
    return 'mismatch'
