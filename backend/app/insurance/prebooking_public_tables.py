"""Keep public benefit table cells in their original row and network column."""
from __future__ import annotations

import re


def scoped_rows(cells: list[list[str | None]]) -> list[str]:
    if len(cells) < 2:
        return []
    headers = [" ".join(str(cell or "").split()) for cell in cells[0]]
    tiers = [(index, "out-of-network" if re.search(r"\bout[- ]of[- ]network\b", cell, re.I) else "in-network")
             for index, cell in enumerate(headers) if re.search(r"\b(?:in[- ]network|out[- ]of[- ]network)\b", cell, re.I)]
    if not tiers or not headers or tiers[0][0] == 0:
        return []
    rows = []
    for row in cells[1:]:
        if not row or len(row) != len(headers) or not row[0]:
            continue
        service = " ".join(str(row[0]).split())
        for column, network in tiers:
            value = " ".join(str(row[column] or "").split())
            # The network cell must state its own deductible conditions. A
            # nearby cell is not evidence that the same conditions apply.
            if value and re.search(r"copay|coinsurance|deductible", value, re.I):
                rows.append(f"{network} {service} {value}")
    return rows
