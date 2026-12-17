"""Practice-scoped eCW policy locator and durable synchronization checkpoints."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date

from app.core import patient_store


def initialize(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS prebooking_ecw_charts (
        practice_id TEXT NOT NULL, chart_id TEXT NOT NULL, last_encounter DATE NOT NULL,
        refreshed_at TIMESTAMPTZ, next_refresh TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (practice_id, chart_id)
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS prebooking_ecw_charts_due
        ON prebooking_ecw_charts (practice_id, next_refresh)""")
    db.execute("""CREATE TABLE IF NOT EXISTS prebooking_ecw_members (
        practice_id TEXT NOT NULL, match_key TEXT NOT NULL, chart_id TEXT NOT NULL,
        PRIMARY KEY (practice_id, match_key, chart_id),
        FOREIGN KEY (practice_id, chart_id) REFERENCES prebooking_ecw_charts (practice_id, chart_id) ON DELETE CASCADE
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS prebooking_ecw_members_chart
        ON prebooking_ecw_members (practice_id, chart_id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS prebooking_ecw_scan_days (
        practice_id TEXT NOT NULL, day DATE NOT NULL, next_scan TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (practice_id, day)
    )""")


@contextmanager
def lease(practice: str):
    """Serialize work across overlapping ECS tasks without holding a transaction."""
    with patient_store._connection() as db:
        row = db.execute("SELECT pg_try_advisory_lock(hashtext(%s), hashtext(%s)) AS acquired",
                         ("prebooking_ecw_identity_sync", practice)).fetchone()
        db.commit()
        yield row["acquired"]


def next_day(practice: str, today: date) -> date | None:
    with patient_store._connection() as db:
        db.execute("""INSERT INTO prebooking_ecw_scan_days (practice_id, day)
            SELECT %s, day::date FROM generate_series(%s::date - 365, %s::date + 14, interval '1 day') AS day
            ON CONFLICT DO NOTHING""", (practice, today, today))
        db.execute("DELETE FROM prebooking_ecw_scan_days WHERE practice_id = %s AND day < %s::date - 365",
                   (practice, today))
        row = db.execute("""SELECT day FROM prebooking_ecw_scan_days
            WHERE practice_id = %s AND next_scan <= now()
            ORDER BY CASE WHEN day >= %s::date - 2 THEN 0 ELSE 1 END, next_scan, abs(day - %s::date)
            LIMIT 1""", (practice, today, today)).fetchone()
        return row["day"] if row else None


def scanned(practice: str, day: date, today: date, charts: set[str] | None) -> None:
    with patient_store._connection() as db:
        if charts:
            db.execute("""INSERT INTO prebooking_ecw_charts (practice_id, chart_id, last_encounter)
                SELECT %s, unnest(%s::text[]), %s
                ON CONFLICT (practice_id, chart_id) DO UPDATE SET
                    last_encounter = GREATEST(prebooking_ecw_charts.last_encounter, EXCLUDED.last_encounter),
                    next_refresh = CASE WHEN EXCLUDED.last_encounter > prebooking_ecw_charts.last_encounter
                        THEN LEAST(prebooking_ecw_charts.next_refresh, now()) ELSE prebooking_ecw_charts.next_refresh END""",
                       (practice, sorted(charts), day))
        db.execute("""UPDATE prebooking_ecw_scan_days SET next_scan = now() + %s::interval
            WHERE practice_id = %s AND day = %s""",
                   ("1 hour" if charts is None else "1 day" if (today - day).days <= 2 else "30 days", practice, day))


def due_charts(practice: str, limit: int) -> list[str]:
    with patient_store._connection() as db:
        rows = db.execute("""SELECT chart_id FROM prebooking_ecw_charts
            WHERE practice_id = %s AND next_refresh <= now()
            ORDER BY next_refresh, last_encounter DESC, chart_id LIMIT %s""", (practice, limit)).fetchall()
        return [row["chart_id"] for row in rows]


def replace(practice: str, chart: str, keys: set[str] | None) -> None:
    """A completed read replaces policies. An error preserves the last good snapshot."""
    with patient_store._connection() as db:
        if keys is None:
            db.execute("""UPDATE prebooking_ecw_charts SET next_refresh = now() + interval '1 hour'
                WHERE practice_id = %s AND chart_id = %s""", (practice, chart))
            return
        db.execute("""UPDATE prebooking_ecw_charts SET refreshed_at = now(), next_refresh = now() + interval '14 days'
            WHERE practice_id = %s AND chart_id = %s""", (practice, chart))
        db.execute("DELETE FROM prebooking_ecw_members WHERE practice_id = %s AND chart_id = %s", (practice, chart))
        if keys:
            db.execute("""INSERT INTO prebooking_ecw_members (practice_id, match_key, chart_id)
                SELECT %s, unnest(%s::text[]), %s""", (practice, sorted(keys), chart))


def candidates(practice: str, key: str, limit: int) -> list[str]:
    with patient_store._connection() as db:
        db.execute("SET LOCAL statement_timeout = '1500ms'")
        rows = db.execute("""SELECT m.chart_id FROM prebooking_ecw_members m
            JOIN prebooking_ecw_charts c USING (practice_id, chart_id)
            WHERE m.practice_id = %s AND m.match_key = %s AND c.refreshed_at >= now() - interval '30 days'
            ORDER BY m.chart_id LIMIT %s""", (practice, key, limit)).fetchall()
        return [row["chart_id"] for row in rows]
