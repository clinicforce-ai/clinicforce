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


def test_in_person_office_status_ignores_separate_virtual_care_exclusion():
    payload = {"plans": [{"name": "Example Commercial POS", "benefits": {
        "statuses": [
            {"status": "ACTIVE_COVERAGE", "service": {"system": "STC", "value": "30"}},
            {"status": "ACTIVE_COVERAGE", "service": {"system": "STC", "value": "98"}},
        ],
        "coPayment": [{"service": {"system": "STC", "value": "98"},
                       "coverageLevel": "FAMILY", "network": {"indicator": "Y"},
                       "amount": "50", "messages": ["Specialist Visit or Evaluation"]}],
        "nonCovered": [{"service": {"system": "STC", "value": "98"},
                        "messages": ["Teladoc Virtual Primary Care General Medicine/EXCLUSION"]}],
    }}]}

    office = normalize_stedi_271(payload, "98", False, procedure_code="99204",
        office_visit=True, service_date="2026-12-15", place_of_service="11",
        provider_specialties=["Neurology"])

    assert office["active"] is True
    assert office["coverage_status_conflict"] is False
    assert office["copay_cents"] == 5000

    from copy import deepcopy
    broad_exclusion = deepcopy(payload)
    broad_exclusion["plans"][0]["benefits"]["nonCovered"][0]["messages"] = ["Office Visits Excluded"]
    blocked = normalize_stedi_271(broad_exclusion, "98", False,
        procedure_code="99204", office_visit=True, service_date="2026-12-15",
        place_of_service="11", provider_specialties=["Neurology"])
    assert blocked["active"] is not True


def test_aetna_in_person_specialist_rows_do_not_mix_with_primary_or_virtual_visits():
    def term(value, notes, *, kind, office=True):
        row = {"service": {"system": "STC", "value": "98"},
               "coverageLevel": "FAMILY", "network": {"indicator": "Y"},
               "messages": notes}
        if office:
            row["placesOfService"] = [{"code": "11"}]
        row["amount" if kind == "copay" else "percent"] = value
        return row

    payload = {"payerId": "60054", "plans": [{"name": "Open Access MC", "benefits": {
        "statuses": [{"status": "ACTIVE_COVERAGE",
                      "service": {"system": "STC", "value": "98"}}],
        "coPayment": [
            term("50", ["All Other In-Network Providers",
                        "Specialist Visit or Evaluation,COPAY INCLUDED IN OOP"], kind="copay"),
            term("25", ["Patient's Primary Care Physician"], kind="copay"),
            term("25", ["All Other In-Network Providers", "Walk In Clinic Visit"],
                 kind="copay", office=False),
            term("25", ["Primary Care Visit or Evaluation"], kind="copay"),
            term("50", ["Telemedicine Specialist Visit"], kind="copay", office=False),
        ],
        "coInsurance": [
            term("0", ["All Other In-Network Providers", "Specialist Visit or Evaluation"],
                 kind="coinsurance"),
            term("0", ["All Other In-Network Providers", "Telemedicine Specialist Visit"],
                 kind="coinsurance", office=False),
        ],
    }}]}

    specialist = normalize_stedi_271(payload, "98", True, procedure_code="99204",
        office_visit=True, service_date="2026-12-15", place_of_service="11",
        provider_specialties=["Neurology"])
    unknown_role = normalize_stedi_271(payload, "98", True, procedure_code="99204",
        office_visit=True, service_date="2026-12-15", place_of_service="11")

    assert specialist["copay_cents"] == 5000
    assert specialist["coinsurance_percent"] == "0"
    assert unknown_role["copay_cents"] is None
    from copy import deepcopy
    other_product = deepcopy(payload)
    other_product["plans"][0]["name"] = "Different POS"
    # The identical explicit provider-role and in-person benefit scope is
    # sufficient for another product too. Unknown provider roles still fail.
    assert normalize_stedi_271(other_product, "98", True, procedure_code="99204",
        office_visit=True, service_date="2026-12-15", place_of_service="11",
        provider_specialties=["Neurology"])["copay_cents"] == 5000


def test_out_of_network_office_copay_excludes_pcp_and_virtual_schedule_for_specialist():
    def copay(amount, note):
        return {"service": {"system": "STC", "value": "98"}, "coverageLevel": "INDIVIDUAL",
                "network": {"indicator": "N"}, "timeQualifier": "DAY",
                "amount": amount, "messages": [note]}

    copays = [
        copay("30", "DEDUCTIBLE WAIVED; OFFICE VISITS, SPECIALIST"),
        copay("0", "DEDUCTIBLE WAIVED; OFFICE VISITS, PCP; OFFICE VISITS, DIRECT CARE IN OFFICE, PCP; "
              "NETWORK OPTION, OFFICE COPAY PCP; "
              "TELEMEDICINE SERVICES, PCP; TELEMEDICINE SERVICES, SPECIALIST"),
    ]
    payload = {"plans": [{"name": "Example Medical PPO", "benefits": {
        "statuses": [{"status": "ACTIVE_COVERAGE", "service": {"system": "STC", "value": "30"}}],
        "coPayment": copays,
    }}]}

    def office(specialty):
        return normalize_stedi_271(
            payload, "98", False, provider_out_of_network_verified=True, procedure_code="99203",
            office_visit=True, service_date="2026-12-18", place_of_service="11",
            provider_specialties=[specialty],
        )

    assert office("Neurology")["copay_cents"] == 3000
    assert office("Neurology")["copay_id"] == "plans[0].benefits.coPayment[0]"
    assert office("Family Medicine")["copay_cents"] != 3000
    copays[1]["messages"][0] += "; OFFICE VISITS, SPECIALIST"
    assert office("Neurology")["copay_cents"] is None
