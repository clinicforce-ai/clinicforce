"""Dated, non-member fee benchmarks for refundable prebooking deposits."""

from __future__ import annotations

from datetime import date

from app.insurance import commercial_store


def current(codes: list[str], service_date: str) -> dict[str, dict]:
    """Prefer the clinic Medicare schedule, then the lowest current payer fee.

    These rows are deposit references only. They never establish this member's
    contracted or out-of-network allowed amount.
    """
    requested = sorted({str(code) for code in codes if code})
    if not requested:
        return {}
    day = date.fromisoformat(service_date).isoformat()
    with commercial_store._connection() as db:
        medicare = db.execute('''SELECT DISTINCT ON (code) code,allowed_cents,source_reference,effective_from
            FROM medicare_fee_schedule WHERE code=ANY(%s) AND effective_from<=%s
            AND allowed_cents>0 ORDER BY code,effective_from DESC''', (requested, day)).fetchall()
        payer = db.execute('''WITH latest AS (
              SELECT DISTINCT ON (payer_key,category,code) code,allowed_cents,source_reference,effective_from
              FROM payer_fee_schedule WHERE code=ANY(%s) AND effective_from<=%s
              AND allowed_cents>0 ORDER BY payer_key,category,code,effective_from DESC
            ) SELECT DISTINCT ON (code) code,allowed_cents,source_reference,effective_from
              FROM latest ORDER BY code,allowed_cents,source_reference''', (requested, day)).fetchall()
    answer = {row['code']: {'unit_cents': row['allowed_cents'],
                           'source': str(row['source_reference']), 'basis': 'medicare_fee_benchmark'}
              for row in medicare}
    for row in payer:
        answer.setdefault(row['code'], {'unit_cents': row['allowed_cents'],
            'source': str(row['source_reference']), 'basis': 'payer_fee_benchmark'})
    return answer
