"""Keep public benefit table cells in their original row and network column."""
from __future__ import annotations

import re


def scoped_rows(cells: list[list[str | None]]) -> list[str]:
    if len(cells) < 2:
        return []
    headers = [" ".join(str(cell or "").split()) for cell in cells[0]]
    sbc = (len(headers) == 5 and headers[0].casefold() == "common medical event"
           and "services you may need" in headers[1].casefold()
           and "what you will pay" in headers[2].casefold()
           and "exceptions" in headers[4].casefold())
    if sbc:
        tiers = [" ".join(str(cell or "").split()).casefold() for cell in cells[1]]
        if (len(tiers) != 5 or not tiers[2].startswith("network provider")
                or not tiers[3].startswith("out-of-network provider")):
            return []
        rows = []
        for row in cells[2:]:
            if len(row) != 5 or not row[1]:
                continue
            service = " ".join(row[1].split())
            value = " ".join(str(row[3] or "").split())
            limitations = " ".join(str(row[4] or "").split())
            if (value.casefold() == "not covered" and not re.search(
                    r"\b(?:except|unless|may|prior authorization|approved|approval|emergency|referral)\b", limitations, re.I)):
                rows.append(f"out-of-network {service} Not Covered")
        return rows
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
