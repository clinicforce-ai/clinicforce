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
        {"status": "Active", "service": {"system": "STC", "value": "30"}},
        {"status": "INACTIVE", "service": {"system": "STC", "value": "30"}},
    ]}}]}

    assert coverage_evidence(payload, "2026-11-30")["status"] == "CONFLICT"


def test_unknown_tier_active_coverage_and_office_only_coinsurance_rows():
    """A general enrollment status survives an unknown network indicator.

    Named non-face-to-face, education and PCP rows cannot conflict with an
    in-person specialist office E/M row in the same STC 98 response.
    """
    def term(note, *, stc='98'):
        return {"percent": "20", "coverageLevel": "INDIVIDUAL",
                "network": {"indicator": "Y"},
                "service": {"system": "STC", "value": stc},
                "messages": [note]}

    payload = {"plans": [{"name": "Example Blue PPO", "dates": {"planBegin": "2026-04-01"},
        "benefits": {"statuses": [{"status": "ACTIVE_COVERAGE", "coverageLevel": "FAMILY",
            "network": {"indicator": "U"}, "service": {"system": "STC", "value": "30"}}],
        "coInsurance": [term("DIAGNOSTIC/PHYSICIAN - NON FACE TO FACE - IP"),
                        term("OFFICE VISITS"), term("DIABETIC EDUCATION - OFFICE"),
                        term("OFFICE VISIT PCP", stc="BY")]}}]}

    # A network-unknown medical status is selected as enrollment by the visit
    # normalizer; this broad evidence reader does not establish it on its own.
    assert coverage_evidence(payload, "2026-12-15")["status"] == "UNKNOWN"
    benefits = normalize_stedi_271(payload, "98", True, procedure_code="99203",
        office_visit=True, service_date="2026-12-15", place_of_service="11",
        office_service_types=["98", "BY", "1"], provider_specialties=["Neurology"])
    assert benefits["active"] is True
    assert benefits["coverage_evidence"]["status"] == "ACTIVE"
    assert benefits["coinsurance_percent"] == "20"
    assert benefits["coinsurance_id"] == "plans[0].benefits.coInsurance[1]"
    assert not any("different coinsurance rows" in reason for reason in benefits["review_reasons"])
