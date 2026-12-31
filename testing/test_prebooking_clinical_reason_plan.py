"""Reason-grounded prospective clinical planning."""
import asyncio
from unittest.mock import AsyncMock
import pytest

from app.insurance import cpt_policy_seed, prebooking, prebooking_bootstrap, prebooking_clinical_plan
from app.api.routers.staff_flow import prebooking_office_history
from app.api.schemas.prebooking import PrebookingPlanResponse

POLICY = {"version": 2, **cpt_policy_seed.active_config()}


def plan(monkeypatch, reason, visit_type="established"):
    monkeypatch.setattr(prebooking_bootstrap.cpt_policy, "load", lambda _: POLICY)
    monkeypatch.setattr(prebooking_bootstrap.cpt_suggester, "suggest_preliminary_cpt_codes", lambda *_, **__: {"groups": []})
    monkeypatch.setattr(prebooking_bootstrap.prebooking_emg_plan, "_model_scope", lambda *_: {})
    result = prebooking_bootstrap.plan(reason, visit_type, "primary")
    PrebookingPlanResponse.model_validate(result)
    return result


def selected(result):
    return [(row["code"], row["default_units"]) for group in result["groups"]
            for row in group["codes"] if row["selected_by_default"]]


@pytest.mark.parametrize("reason,expected", [
    ("Botox injection for chronic migraine, 155 units", [("64615", 1), ("J0585", 155)]),
    ("Botox injection for chronic migraine, 155 units, clinic supplies", [("64615", 1), ("J0585", 155)]),
    ("Botox injection for chronic migraine, 155 units, specialty pharmacy supplies", [("64615", 1)]),
    ("Botox injection for hemifacial spasm", [("64612", 1)]),
    ("Botox treatment", []), ("Injection", []), ("EEG", []),
    ("Routine EEG awake and drowsy for 20 minutes", [("95816", 1)]),
    ("EEG planned for 45 minutes", [("95812", 1)]),
    ("Routine EEG 20 minutes", []), ("Video EEG for 45 minutes", []),
    ("EEG awake and drowsy 20 minutes or 45 minutes", []),
    ("Consult for Botox", [("99213", 1)]), ("Follow-up after Botox", [("99213", 1)]),
    ("Discuss possible EMG", [("99213", 1)]), ("Headache", [("99213", 1)]),
    ("Follow-up, moderate MDM", [("99214", 1)]),
    ("30-minute appointment for headache", [("99213", 1)]),
    ("Trigger point injection planned in two muscles", [("20552", 1)]),
    ("Trigger point injection planned in three muscles", [("20553", 1)]),
])
def test_reason_grounded_scope(monkeypatch, reason, expected):
    result = plan(monkeypatch, reason)
    assert selected(result) == expected
    if not expected or reason.startswith("Botox injection for hemifacial"):
        assert result["planning"]["question"]


def test_office_and_needle_alternatives(monkeypatch):
    result = plan(monkeypatch, "Follow-up, moderate MDM")
    assert {row["code"] for group in result["groups"] for row in group["codes"]} == {"99212", "99213", "99214", "99215"}
    assert selected(plan(monkeypatch, "Consultation, total physician time 30 minutes", "new")) == [("99203", 1)]
    emg = plan(monkeypatch, "EMG")
    group = next(row for row in emg["groups"] if row["label"] == "Planned needle EMG")
    assert {row["code"] for row in group["codes"]} == {"95885", "95886", "95887"}
    confirmed = [{"code": "95910", "units": 1}, {"code": "95885", "units": 2}]
    assert prebooking.provisional_scope("EMG", "clinic_scenario", confirmed)
    assert not prebooking.provisional_scope("EMG", "front_desk_correction", confirmed)


def test_units_and_unresolved_drug_are_checked():
    assert prebooking.validate_services([{"code": "J0585", "units": 155}], "established", "Botox")
    assert prebooking.provisional_scope("Botox injection for hemifacial spasm", "front_desk_correction",
                                       [{"code": "64612", "units": 1}])
    for code, units in [("99213", 2), ("95909", 2), ("95886", 5), ("J0585", 10001)]:
        with pytest.raises(prebooking.ServiceUnitsNeedConfirmation):
            prebooking.validate_services([{"code": code, "units": units}], "established", "")


def test_repeat_history_is_provisional_and_does_not_copy_drug_units():
    scenario, _ = prebooking_clinical_plan.propose("Repeat Botox", POLICY,
        [{"reason": "Botox hemifacial spasm", "coded_services": ["64612", "J0585"]}])
    assert scenario["codes"] == [{"code": "64612", "units": 1}]
    assert scenario["source"] == "clinic_scenario" and scenario["question"]


def test_verified_returning_multiline_preserves_testing(monkeypatch):
    details = {"visit_type": "new", "reason": "EMG plus separate office visit", "planning_source": "clinic_scenario"}
    lines = prebooking.validate_services([{"code": "99204", "units": 1}, {"code": "95909", "units": 1},
                                          {"code": "95885", "units": 1}], "new", details["reason"])
    monkeypatch.setattr(prebooking_office_history.cpt_policy, "load", lambda _: POLICY)
    monkeypatch.setattr(prebooking_office_history.prebooking_ecw, "established_office", AsyncMock(return_value=True))
    async def required(_name, action):
        return await action()
    monkeypatch.setattr(prebooking_office_history.prebooking_runtime, "required", required)
    updated = asyncio.run(prebooking_office_history.adjust(details, "primary", "2026-12-22",
        {"rendering_npi": "1234567890"}, {"source": {"_patient_id": "synthetic"}}, lines))
    assert [line["code"] for line in updated] == ["99213", "95909", "95885"]


def test_spelled_nerve_study_count_stays_exact_and_needle_scope_provisional(monkeypatch):
    result = plan(monkeypatch, "Hand numbness, EMG and six nerve conduction studies planned")
    assert selected(result) == [("95909", 1), ("95886", 1)]
    assert not result["planning"]["question"] and any("needle" in x for x in result["planning"]["assumptions"])
    assert result["planning"]["source"] == "clinic_scenario"
    conflict = plan(monkeypatch, "EMG, six nerve conduction studies; CPT 95913")
    assert not selected(conflict) and "disagree" in conflict["planning"]["question"]


def test_drug_supply_must_be_documented_even_with_clinician_quantity_confirmation(monkeypatch):
    reason = "Botox injection for chronic migraine, 155 units"
    result = plan(monkeypatch, reason)
    assert result["planning"]["question"] and "supply" in result["planning"]["question"]
    assert result["planning"]["source"] == "clinic_scenario"
    selected_rows = [{"code": "64615", "units": 1}, {"code": "J0585", "units": 155}]
    assert prebooking.provisional_scope(reason, "front_desk_correction", selected_rows)
    assert not prebooking.provisional_scope(reason + ", clinic supplies", "front_desk_correction", selected_rows)
    assert prebooking.provisional_scope(reason + ", specialty pharmacy supplies", "front_desk_correction", selected_rows)
    assert not prebooking.provisional_scope(reason + ", specialty pharmacy supplies", "front_desk_correction", selected_rows[:1])


def test_migraine_suggestions_cannot_mislabel_multi_day_video_eeg():
    from app.insurance import prebooking_visit_plan
    groups = [{"label": "EEG testing", "codes": [
        {"code": "95724", "description": "Routine EEG 20–40 minutes"},
        {"code": "95812", "description": "EEG 1 hour"},
        {"code": "95816", "description": "EEG 1–2 hours"}]}]
    result = prebooking_visit_plan.build("migraine", "new", {"groups": groups}, POLICY)
    assert selected(result) == [("99204", 1)]
    eeg = result["groups"][1]
    assert eeg["selection_mode"] == "single"
    assert [(item["code"], item["label"]) for item in eeg["codes"]] == [
        ("95812", "Extended EEG · 41–60 minutes"), ("95816", "Routine EEG · awake and drowsy")]
    explicit = prebooking_visit_plan.build("CPT 95724", "new", {"groups": groups}, POLICY)
    assert selected(explicit) == [("95724", 1)]
    assert "video EEG" in explicit["groups"][0]["codes"][0]["label"]
