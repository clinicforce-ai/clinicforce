"""Small, defensive X12 835 reader for staff reconciliation.

It intentionally returns only adjudication totals and claim-control identifiers;
the encrypted original is retained in the practice document store.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation


def _cents(value: str) -> int:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("The ERA contains an invalid payment amount.") from exc
    if not amount.is_finite() or amount < 0 or amount > 100_000_000 or amount.as_tuple().exponent < -2:
        raise ValueError("The ERA contains an invalid payment amount.")
    return int(amount * 100)


def _segments(content: bytes) -> list[list[str]]:
    try:
        text = content.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("Upload the original ASCII X12 835 ERA file.") from exc
    text = text.lstrip("\ufeff\r\n \t")
    if not text.startswith("ISA") or len(text) < 4:
        raise ValueError("Upload an X12 835 ERA beginning with ISA.")
    element = text[3]
    terminator = text[105] if len(text) > 105 and text[105] not in "\r\n" else "~" if "~" in text else "\n"
    rows = [[item.strip() for item in segment.strip().split(element)] for segment in text.split(terminator) if segment.strip()]
    if not rows or rows[0][0] != "ISA" or not any(row and row[0] == "GS" and len(row) > 1 and row[1] == "HP" for row in rows):
        raise ValueError("Upload a valid X12 health-care payment (835) file.")
    if not any(row and row[0] == "ST" and len(row) > 1 and row[1] == "835" for row in rows):
        raise ValueError("The X12 file is not an 835 ERA.")
    return rows


def parse(content: bytes) -> dict:
    """Parse final claim totals from one X12 835 interchange without logging PHI."""
    rows = _segments(content)
    payment, payment_date, payer, payer_id, claims = None, None, "", "", []
    for row in rows:
        tag = row[0]
        if tag == "BPR" and len(row) > 2:
            payment, payment_date = _cents(row[2]), row[16] if len(row) > 16 else ""
        elif tag == "N1" and len(row) > 1 and row[1] == "PR":
            payer, payer_id = (row[2] if len(row) > 2 else ""), (row[4] if len(row) > 4 else "")
        elif tag == "CLP":
            if len(row) < 8:
                raise ValueError("The ERA contains an incomplete claim payment segment.")
            claims.append({"patient_control_number": row[1], "status_code": row[2], "billed_cents": _cents(row[3]),
                           "insurer_paid_cents": _cents(row[4]), "patient_responsibility_cents": _cents(row[5]),
                           "payer_claim_control_number": row[7]})
    if payment is None or not claims:
        raise ValueError("The ERA does not contain a payment total and at least one claim payment.")
    return {"payment_cents": payment, "payment_date": payment_date, "payer": payer, "payer_id": payer_id,
            "claim_count": len(claims), "claims": claims}


def service_allowances(content: bytes, claim_ids: set[str]) -> list[dict]:
    """Read explicit AMT B6 line allowances from exact claim-control matches."""
    rows = _segments(content)
    component = rows[0][16] if len(rows[0]) > 16 else ':'
    matched = False
    service = None
    payer_id = None
    found = []
    for row in rows:
        tag = row[0]
        if tag == 'N1' and len(row) > 4 and row[1] == 'PR':
            payer_id = row[4]
        elif tag == 'CLP':
            matched = len(row) > 2 and row[1] in claim_ids and row[2] in {'1', '2', '3', '19', '20', '21'}
            service = None
        elif tag == 'SVC':
            service = None
            if matched and len(row) > 4:
                code = row[1].split(component)
                if len(code) >= 2 and code[0] in {'HC', 'AD'}:
                    service = {'code': code[1], 'modifiers': code[2:], 'payer_id': payer_id,
                               'submitted_cents': _cents(row[2]), 'paid_units': row[5] if len(row) > 5 else None}
        elif tag == 'DTM' and service is not None and len(row) > 2 and row[1] == '472':
            service['service_date'] = row[2]
        elif tag == 'AMT' and service is not None and len(row) > 2 and row[1] == 'B6':
            found.append({**service, 'allowed_cents': _cents(row[2])})
    return found
