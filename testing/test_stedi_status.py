"""Dated medical coverage status must reflect the payer's actual status rows."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.insurance.stedi_benefits.fields import coverage_evidence
from app.insurance.stedi_benefits.normalize import normalize_stedi_271
from app.insurance.amount_explanation import _cash_cause


def test_expired_inactive_medical_coverage_is_not_an_active_inactive_conflict():
    payload = {
        "subscriber": {"dates": {
            "plan": {"start": "2026-11-30"},
            "eligibility": {"start": "2019-12-04", "end": "2026-10-31"},
        }},
        "plans": [{"name": "Example Medical PPO", "benefits": {"statuses": [
            {"status": "INACTIVE", "service": {"system": "STC", "value": "30"},
             "dates": {"eligibility": {"start": "2019-12-04", "end": "2026-10-31"}}},
        ], "nonCovered": [
            {"service": {"system": "STC", "value": "98"}},
        ]}}],
    }

    coverage = coverage_evidence(payload, "2026-11-30")

    assert coverage["reported_status"] == "INACTIVE"
    assert coverage["status"] == "INACTIVE"
    assert coverage["end"] == "2026-10-31"
    benefits = normalize_stedi_271(
        payload, "98", True, procedure_code="99214", office_visit=True,
        service_date="2026-11-30", place_of_service="11",
    )
    assert benefits["active"] is False
    assert benefits["coverage_status_conflict"] is False
    assert benefits["copay_cents"] is None
    cause, code = _cash_cause(
        {"checked_at": "2026-11-29T20:18:56Z"}, {}, {}, {},
        "in_network", benefits, [], "",
    )
    assert code == "inactive_coverage"
    assert "no active coverage" in cause


def test_actual_active_and_inactive_medical_rows_remain_a_conflict():
    payload = {"plans": [{"name": "Example Medical PPO", "benefits": {"statuses": [
        {"status": "ACTIVE_COVERAGE", "service": {"system": "STC", "value": "30"}},
        {"status": "INACTIVE", "service": {"system": "STC", "value": "30"}},
    ]}}]}

    assert coverage_evidence(payload, "2026-11-30")["status"] == "CONFLICT"
