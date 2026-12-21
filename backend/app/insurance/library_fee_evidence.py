"""Read exact fee-workbook source cells as research evidence, never contract authority."""
from __future__ import annotations

import re

from app.insurance import commercial, payer_fees

_CODE_HEADERS = {'cpt', 'cptcode', 'cptcodes', 'hcpcs', 'hcpcscode', 'procedurecode', 'procedurecodes', 'code'}
_CODE = re.compile(r'([A-Z]\d{4}|\d{5})(?:\.0+)?\Z')
_FEE_HEADING = re.compile(r'\b(?:allowed|allowance|fees?|rates?|reimbursement)\b', re.I)


def _family(value: str) -> str:
    # Preserve source spelling in evidence. These variants identify a payer
    # label for research only, never a product, transaction route or rate.
    text = re.sub(r'\bwellpiont\b', 'wellpoint', value, flags=re.I)
    text = re.sub(r'\bmultipan\b', 'multiplan', text, flags=re.I)
    if key := payer_fees.payer_key(text):
        return key
    if re.search(r'\baetna\b', text, re.I):
        return 'aetna'
    if re.search(r'\b(?:bcbs(?:tx)?|blue cross|blue shield)\b', text, re.I):
        return 'bcbs'
    if (re.match(r'\s*(?:traditional\s+|original\s+)?medicare\b', text, re.I)
            and not re.search(r'\b(?:advantage|part\s*[cd])\b', text, re.I)):
        return 'medicare'
    return ''


def _matches(label: str, payer_names: list[str]) -> bool:
    family = _family(label)
    if family:
        return any(_family(name) == family for name in payer_names)
    # An unbranded Medicare Advantage header cannot establish the Original
    # Medicare fee category. Other issuer names need a complete heading token.
    if re.match(r'\s*medicare\b', label, re.I):
        return False
    heading = ' '.join(re.findall(r'[a-z0-9]+', label.casefold()))
    return any(len(key := ' '.join(re.findall(r'[a-z0-9]+', name.casefold()))) >= 3
               and (heading == key or heading.startswith(key + ' ')) for name in payer_names)


def _column_index(label: str) -> int:
    value = 0
    for letter in label:
        value = value * 26 + ord(letter) - ord('A') + 1
    return value - 1


def _column_name(index: int) -> str:
    name = ''
    while index >= 0:
        index, remainder = divmod(index, 26)
        name = chr(ord('A') + remainder) + name
        index -= 1
    return name


def _code(cell: object) -> str:
    match = _CODE.fullmatch(str(cell or '').strip().upper())
    return match[1] if match else ''


def _header_groups(table: dict):
    rows = table.get('rows') or []
    numbers = table.get('row_numbers') or list(range(1, len(rows) + 1))
    headers = []
    for index, row in enumerate(rows):
        code_columns = [i for i, value in enumerate(row) if commercial._key(value) in _CODE_HEADERS]
        if len(code_columns) == 1 and any(_FEE_HEADING.search(str(value or '')) for value in row):
            headers.append((index, code_columns[0]))
    for position, (start, code_column) in enumerate(headers):
        end = headers[position + 1][0] if position + 1 < len(headers) else len(rows)
        columns = {i: str(value).strip() for i, value in enumerate(rows[start])
                   if _FEE_HEADING.search(str(value or ''))}
        # A merged heading explicitly covers its full column range. Blank
        # unmerged headers do not inherit a neighbour's payer identity.
        for merged in table.get('merged_ranges') or []:
            match = re.fullmatch(r'([A-Z]+)(\d+):([A-Z]+)(\d+)', merged)
            if not match or int(match[2]) != numbers[start]:
                continue
            first, last = _column_index(match[1]), _column_index(match[3])
            if first in columns and 0 <= first <= last < 100:
                for column in range(first, last + 1):
                    columns.setdefault(column, columns[first])
        first_data = next((i for i in range(start + 1, end)
                           if code_column < len(rows[i]) and _code(rows[i][code_column])), end)
        end = next((i for i in range(first_data + 1, end)
                    if not any(str(value or '').strip() for value in rows[i])), end)
        subheaders = {column: [str(rows[i][column]).strip() for i in range(start + 1, first_data)
                               if column < len(rows[i]) and str(rows[i][column] or '').strip()]
                      for column in columns}
        yield rows, numbers, first_data, end, code_column, columns, subheaders


def contains_payer(tables: list[dict], payer_names: list[str]) -> bool:
    return any(_matches(heading, payer_names) for table in tables
               for _, _, _, _, _, columns, _ in _header_groups(table) for heading in columns.values())


def source_rows(tables: list[dict], payer_names: list[str], codes: list[str]) -> list[dict]:
    """Return only exact selected CPT rows and payer-labelled amount columns."""
    selected = {_code(code) for code in codes} - {''}
    found = []
    for table in tables:
        for rows, numbers, start, end, code_column, columns, subheaders in _header_groups(table):
            matching = {column: heading for column, heading in columns.items() if _matches(heading, payer_names)}
            if not matching:
                continue
            for index in range(start, end):
                row = rows[index]
                code = _code(row[code_column]) if code_column < len(row) else ''
                if code not in selected:
                    continue
                for column, heading in matching.items():
                    value = str(row[column] or '').strip() if column < len(row) else ''
                    found.append({'cpt': code, 'locator': table['locator'], 'row': numbers[index],
                                  'cell': f'{_column_name(column)}{numbers[index]}',
                                  'column_headers': [heading, *subheaders[column]], 'value': value,
                                  'authority': 'source_reference_only'})
    return found
