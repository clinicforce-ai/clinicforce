"""Synthetic 271 and ordinary staff workflow regressions for Medicare scheduling."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.api.routers import staff
from app.api.routers.staff_flow import staff_prebooking, staff_prebooking_medicare
from app.insurance import prebooking_hets, stedi

DAY = "2026-12-18"
NPI = "1234567893"
RENDERING_NPI = "1720615453"
MBI = "1AC2DE3FG45"
CMS = {"stediId": "JDNSN", "primaryPayerId": "CMS", "displayName": "CMS"}
PRIVATE = {"stediId": "TESTMA", "displayName": "Example Medicare Plans"}
DETAILS = {"given_name": "Pat", "family_name": "Example", "birth_date": "1980-01-01", "member_id": MBI}
PERSON = {"memberId": MBI, "dateOfBirth": DETAILS["birth_date"],
          "name": {"person": {"firstName": "Pat", "lastName": "Example"}}}
CONTEXT = {"id": "office", "status": "verified", "billing_npi": NPI, "rendering_npi": RENDERING_NPI,
           "location_id": "office", "place_of_service": "11"}
ACTOR = {"id": "synthetic-user", "practice_id": "synthetic-clinic", "practice_name": "Example Clinic"}
RAW_START = (
    "ST*271*0001~HL*1**20*1~NM1*PR*2*CMS*****PI*CMS~"
    f"HL*2*1*21*1~NM1*1P*2*EXAMPLE CLINIC*****XX*{NPI}~"
    f"HL*3*2*22*0~NM1*IL*1*EXAMPLE*PAT****MI*{MBI}~DMG*D8*19800101~")
MA = ("EB*U**30*PR~REF*18*H1234~REF*N6*001*Example Medicare Advantage PPO~DTP*290*D8*20260101~"
      "MSG*MA Bill Option Code - C~LS*2120~NM1*PRP*2*Example Medicare Plans~LE*2120~")


def cms_payload(*rows: str) -> dict:
    return {"payerId": "CMS", "payer": {"identification": "CMS"}, "provider": {"npi": NPI},
            "subscriber": PERSON, "id": "ec_synthetic-cms",
            "plans": [{"name": "Original Medicare Part B", "benefits": {
                "statuses": [{"status": "ACTIVE_COVERAGE", "insuranceType": "MEDICARE_PART_B",
                              "service": {"system": "STC", "value": "30"}}]}}],
            "x12": RAW_START + "".join(rows) + "SE*20*0001~"}


def test_hets_reads_active_ma_and_msp_but_ignores_pharmacy_and_expired_primary():
    msp = "EB*R**30*13~DTP*290*RD8*20260101-20261231~LS*2120~NM1*PRP*2*Synthetic Employer Plan~LE*2120~"
    expired = "EB*R**30*15~DTP*290*RD8*20240101-20241231~LS*2120~NM1*PRP*2*Expired Plan~LE*2120~"
    part_d = "EB*U**30*OT~DTP*290*D8*20260101~LS*2120~NM1*PRP*2*Synthetic Part D~LE*2120~"
    payload = cms_payload(MA, msp, expired, part_d)
    result = prebooking_hets.enrollment(payload, DETAILS, CMS, NPI, DAY, current_inquiry=False)
    assert result["medicare_advantage"] == {
        "insurer": "Example Medicare Plans", "plan_type": "PPO", "plan_name": "Example Medicare Advantage PPO",
        "plan_number": "001", "contract_number": "H1234", "bill_option": "C", "conflicting": False, "phone": None,
    }
    assert result["medicare_secondary"] == {"primary_payer": "Synthetic Employer Plan", "reason": "esrd", "phone": None}
    payload["x12"] = payload["x12"].replace("MI*" + MBI, "MI*9AC2DE3FG45")
    assert prebooking_hets.enrollment(payload, DETAILS, CMS, NPI, DAY, current_inquiry=False) == {}


def test_hets_accepts_structured_bill_option_without_inference_from_other_payer():
    payload = cms_payload()
    benefits = payload["plans"][0]["benefits"]
    contact = {"service": {"system": "STC", "value": "30"}, "insuranceType": "PR",
               "relatedEntities": [{"type": "PRIMARY_PAYER", "name": {"organization": "Example Medicare Plans"}}]}
    benefits["otherOrAdditionalPayer"] = [contact]
    assert prebooking_hets.enrollment(payload, DETAILS, CMS, NPI, DAY, current_inquiry=True) == {}
    benefits["contactFollowingEntityForInformation"] = [{**contact, "messages": ["MA Bill Option Code - B"]}]
    evidence = prebooking_hets.enrollment(payload, DETAILS, CMS, NPI, DAY, current_inquiry=True)
    assert evidence["medicare_advantage"]["bill_option"] == "B"
    assert not prebooking_hets.enrollment(payload, DETAILS, CMS, NPI, DAY, current_inquiry=False)


@pytest.mark.parametrize("network", ["in_network", "out_of_network"])
def test_staff_uses_private_current_policy_through_stedi_before_medicare_advantage_confirmation(monkeypatch, network):
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        private_member = "SYNTHETIC-PRIVATE"
        private_payload = {
            "id": "ec_synthetic-ma", "payerId": PRIVATE["stediId"], "provider": {"npi": RENDERING_NPI},
            "subscriber": {**PERSON, "memberId": private_member},
            "plans": [{"name": "Example Medicare Advantage PPO", "benefits": {"statuses": [
                {"status": "ACTIVE_COVERAGE", "service": {"system": "STC", "value": category}}
                for category in ("30", "98")]}}],
        }
        check = AsyncMock(side_effect=[
            {"outcome": "complete", "payload": cms_payload(MA)},
            {"outcome": "complete", "payload": private_payload},
        ])

        async def reprice(calculator, **kwargs):
            assert kwargs["payload"]["id"] == "ec_synthetic-ma"
            assert kwargs["payer"] == PRIVATE and kwargs["details"]["member_id"] == private_member
            return {"network_status": network, "lines": [], "issues": [],
                    "collection": {"basis": "insured_benefits", "amount_cents": 3500, "reason": "Synthetic benefit."}}, kwargs["payload"], set()

        monkeypatch.setattr(staff, "require_staff", AsyncMock(return_value=ACTOR))
        monkeypatch.setattr(staff_prebooking, "origin_ip_chain", lambda _: "192.0.2.42")
        monkeypatch.setattr(staff_prebooking, "_today", lambda: DAY)
        monkeypatch.setattr(staff_prebooking.prebooking_jobs, "enabled", lambda: False)
        monkeypatch.setattr(staff_prebooking.clinic_store, "get_for_practice", lambda *_: {"npi": NPI})
        monkeypatch.setattr(staff_prebooking.prebooking_runtime, "_converse", lambda *_, **__: {})
        monkeypatch.setattr(staff_prebooking.commercial_store, "list_networks", lambda _: [CONTEXT])
        monkeypatch.setattr(staff_prebooking.stedi_financial, "credentials", lambda _: "synthetic-key")
        monkeypatch.setattr(staff_prebooking.stedi_payers, "search_payer", AsyncMock(side_effect=[CMS, PRIVATE]))
        monkeypatch.setattr(staff_prebooking.stedi_payers, "eligibility_enrolled", AsyncMock(return_value=True))
        monkeypatch.setattr(staff_prebooking.prebooking_ecw, "policy", AsyncMock(return_value={
            **DETAILS, "relationship": "self", "other_policies": [
                {**DETAILS, "member_id": private_member, "relationship": "self", "insurer_text": PRIVATE["displayName"]}],
        }))
        monkeypatch.setattr(staff_prebooking.prebooking, "explicit_service_benefits", lambda *_: True)
        monkeypatch.setattr(staff_prebooking.provider_specialty, "lookup", AsyncMock(return_value={}))
        monkeypatch.setattr(staff_prebooking.prebooking_identity, "retain", AsyncMock())
        monkeypatch.setattr(staff_prebooking, "reprice", reprice)
        monkeypatch.setattr(stedi.Client, "check", check)
        monkeypatch.setenv("STEDI_EXECUTION_MODE", "commercial_pilot")
        monkeypatch.setenv("STEDI_LIVE_ELIGIBILITY_ENABLED", "true")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/staff/prebooking-estimate/check", json={
                **DETAILS, "payer_id": "JDNSN", "reason": "Office consultation", "visit_type": "new",
                "network_context_id": "office", "selected_services": [{"code": "99204", "units": 1}],
            })
        assert response.status_code == 200, response.text
        first, second = [call.args[0] for call in check.await_args_list]
        assert first["provider"]["npi"] == NPI and first["subscriber"]["memberId"] == MBI
        assert second["provider"]["npi"] == RENDERING_NPI and second["subscriber"]["memberId"] == private_member
        body = response.json()
        assert body["medicare_scheduling"]["medicare_advantage"]["plan_type"] == "PPO"
        assert body["medicare_scheduling"]["status"] == (
            "do_not_schedule" if network == "out_of_network" else "verification_required")
        assert body["collection"]["amount_cents"] == (0 if network == "out_of_network" else 3500)

    asyncio.run(run())


def test_confirm_insurance_rejects_out_of_network_override_and_validates_msp(monkeypatch):
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        receipt = str(uuid4())
        network = {"network_status": "out_of_network", "can_confirm": True}
        result = {"coverage": {"status": "active_today"}, "medicare_scheduling": {
            "status": "verification_required", "confirmation_token": receipt, "medicare_advantage": network,
            "medicare_secondary": {"primary_payer": "Example Employer Plan", "reason": "working_aged"}}}
        store = staff_prebooking_medicare.prebooking_recovery_store
        checks = []
        monkeypatch.setattr(staff, "require_staff", AsyncMock(return_value=ACTOR))
        monkeypatch.setattr(store, "read", lambda *scope: {"state": "complete", "result": result})
        monkeypatch.setattr(store, "confirm_insurance", lambda *args: checks.append(args) or True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = "/api/staff/prebooking-estimate/confirm-insurance"
            data = {"confirmation_token": receipt, "verified_in_network": True, "msp_reason": "working",
                    "verified_primary_card": True, "verified_primary_network": True, "verified_coordination": True}
            assert (await client.post(path, json=data)).status_code == 422
            network["network_status"] = "unknown"
            assert (await client.post(path, json={**data, "verified_primary_card": False})).status_code == 422
            assert (await client.post(path, json={**data, "msp_reason": "retired"})).status_code == 422
            assert (await client.post(path, json={**data, "msp_reason": "other_or_unknown"})).status_code == 422
            verified = await client.post(path, json={**data, "msp_reason": "other_or_unknown",
                                                      "msp_other_reason": "esrd"})
            assert verified.json() == {"status": "verified"}
            assert verified.headers["cache-control"] == "no-store"
            assert len(checks) == 1 and checks[0][:3] == (receipt, ACTOR["id"], ACTOR["practice_id"])

    asyncio.run(run())


@pytest.mark.parametrize(
    ("msp_code", "primary_id", "secondary_reported", "expected_check", "expected_order"),
    [
        ("12", "PRIMARY-MEMBER", True, True, True),
        ("43", "PRIMARY-MEMBER", False, True, False),
        ("12", "CONFLICTING-MEMBER", True, False, False),
        ("13", "PRIMARY-MEMBER", True, False, False),
        ("15", "PRIMARY-MEMBER", True, False, False),
    ],
)
def test_staff_msp_research_checks_one_bound_primary_without_replacing_medicare_liability(
    monkeypatch, msp_code, primary_id, secondary_reported, expected_check, expected_order,
):
    async def run():
        app = FastAPI()
        app.include_router(staff.router)
        primary = {"stediId": "TESTPRIMARY", "displayName": "Example Employer Plan"}
        primary_reply = {
            "id": "ec_synthetic-primary", "payerId": primary["stediId"], "provider": {"npi": RENDERING_NPI},
            "subscriber": {**PERSON, "memberId": "PRIMARY-MEMBER"},
            "plans": [{"name": "Example Employer Choice PPO", "benefits": {
                "statuses": [{"status": "ACTIVE_COVERAGE", "service": {"system": "STC", "value": "30"}}],
                "limitations": [{"service": {"system": "STC", "value": "30"}, "messages": [
                    "Our records indicate the provider ID you entered is participating in this patient's network."]}],
            }}],
        }
        if secondary_reported:
            primary_reply["plans"][0]["benefits"]["otherOrAdditionalPayer"] = [{
                "service": {"system": "STC", "value": "30"}, "insuranceType": "MEDICARE_PART_B",
                "dates": {"eligibility": {"start": "2026-01-01", "end": "2026-12-31"}},
                "relatedEntities": [{"type": "SECONDARY_PAYER", "name": {"organization": "Medicare Part B"}}],
            }]
        raw_msp = (f"EB*R**30*{msp_code}~REF*IG*PRIMARY-MEMBER~DTP*290*RD8*20260101-20261231~"
                   "LS*2120~NM1*PRP*2*Example Employer Plan~PER*IC**TE*8005550100~LE*2120~")
        check = AsyncMock(side_effect=[
            {"outcome": "complete", "payload": cms_payload(raw_msp)},
            {"outcome": "complete", "payload": primary_reply},
        ])

        async def reprice(calculator, **kwargs):
            assert kwargs["payload"]["id"] == "ec_synthetic-cms" and kwargs["payload"]["_prebooking_hets_msp"]
            assert kwargs["payer"] == CMS and kwargs["details"]["member_id"] == MBI
            return {"network_status": "unknown", "lines": [], "issues": [], "patient_min_cents": 2500,
                    "patient_max_cents": 2500, "collection": {"basis": "insured_benefits", "amount_cents": 2500,
                                                             "reason": "Synthetic Medicare expense."}}, kwargs["payload"], set()

        monkeypatch.setattr(staff, "require_staff", AsyncMock(return_value=ACTOR))
        monkeypatch.setattr(staff_prebooking, "origin_ip_chain", lambda _: "192.0.2.42")
        monkeypatch.setattr(staff_prebooking, "_today", lambda: DAY)
        monkeypatch.setattr(staff_prebooking.prebooking_jobs, "enabled", lambda: False)
        monkeypatch.setattr(staff_prebooking.clinic_store, "get_for_practice", lambda *_: {"npi": NPI})
        monkeypatch.setattr(staff_prebooking.prebooking_runtime, "_converse", lambda *_, **__: {})
        monkeypatch.setattr(staff_prebooking.commercial_store, "list_networks", lambda _: [CONTEXT])
        monkeypatch.setattr(staff_prebooking.stedi_financial, "credentials", lambda _: "synthetic-key")
        monkeypatch.setattr(staff_prebooking.stedi_payers, "search_payer", AsyncMock(side_effect=[CMS, primary]))
        monkeypatch.setattr(staff_prebooking.stedi_payers, "eligibility_enrolled", AsyncMock(return_value=True))
        monkeypatch.setattr(staff_prebooking.prebooking_ecw, "policy", AsyncMock(return_value={
            **DETAILS, "relationship": "self", "other_policies": [
                {**DETAILS, "member_id": primary_id, "relationship": "self", "insurer_text": primary["displayName"]}],
        }))
        monkeypatch.setattr(staff_prebooking.prebooking, "explicit_service_benefits", lambda *_: True)
        monkeypatch.setattr(staff_prebooking.provider_specialty, "lookup", AsyncMock(return_value={}))
        monkeypatch.setattr(staff_prebooking.prebooking_identity, "retain", AsyncMock())
        monkeypatch.setattr(staff_prebooking, "reprice", reprice)
        monkeypatch.setattr(stedi.Client, "check", check)
        monkeypatch.setenv("STEDI_EXECUTION_MODE", "commercial_pilot")
        monkeypatch.setenv("STEDI_LIVE_ELIGIBILITY_ENABLED", "true")

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/staff/prebooking-estimate/check", json={
                **DETAILS, "payer_id": "JDNSN", "reason": "Office consultation", "visit_type": "new",
                "network_context_id": "office", "selected_services": [{"code": "99204", "units": 1}],
            })
        assert response.status_code == 200, response.text
        assert check.await_count == (2 if expected_check else 1)
        body = response.json()
        msp = body["medicare_scheduling"]["medicare_secondary"]
        assert msp["primary_payer"] == primary["displayName"]
        assert "policy_number" not in msp and "phone" not in msp
        assert body["collection"]["amount_cents"] == 0 and body["patient_max_cents"] is None
        assert "99204" in body["payer_call"]["script"] and body["payer_call"]["phone"] == "8005550100"
        if expected_check:
            outbound = check.await_args_list[1].args[0]
            assert outbound["provider"]["npi"] == RENDERING_NPI
            assert outbound["subscriber"]["memberId"] == "PRIMARY-MEMBER"
            assert msp["primary_plan_name"] == "Example Employer Choice PPO"
            assert msp["primary_network_status"] == "in_network"
            assert msp["primary_order_corroborated"] == expected_order
            assert not any("is the rendering provider" in question.lower() for question in body["payer_call"]["questions"])
            assert any("pay first" in question for question in body["payer_call"]["questions"]) is not expected_order
        else:
            assert "primary_plan_name" not in msp

    asyncio.run(run())


@pytest.mark.parametrize('chart,existing,matched', [
    ({'member_id': MBI, 'multiple': True, 'other_policies': [{'member_id': 'SYNTHETIC-SECOND'}]}, None, True),
    (None, None, True),
    (None, {'member_id': MBI, 'multiple': False}, True),
    (None, None, False),
])
def test_active_hets_research_checks_independent_chart_after_patient_binding(monkeypatch, chart, existing, matched):
    from app.insurance import prebooking_ecw, prebooking_medicare
    corroborate = AsyncMock(return_value=chart)
    monkeypatch.setattr(prebooking_ecw, 'corroborate', corroborate)
    details = {**DETAILS, 'given_name': '', 'family_name': ''} if matched else {**DETAILS, 'member_id': '1XX2XX3XX45'}
    reply = {'outcome': 'complete', 'payload': cms_payload()}
    result = asyncio.run(prebooking_medicare.research(None, details, CMS, {'npi': NPI}, reply,
        CONTEXT, existing, DAY, DAY, [], allow_discovery=True, practice_id='primary'))
    if matched and existing is None:
        assert corroborate.await_count == 1
        assert corroborate.await_args.args[1]['given_name'] == 'Pat'
        assert corroborate.await_args.args[3] == DAY
    else:
        corroborate.assert_not_awaited()
    assert result[-1] == (existing or chart)
    assert bool(details.get('ecw_multiple_policies')) == bool(chart and chart.get('multiple'))


@pytest.mark.parametrize("condition,expected", [
    ("verified", "verified"), ("unknown_network", "verification_required"),
    ("nonparticipating", "do_not_schedule"), ("unbound_identity", "verification_required"),
    ("unbound_product", "verification_required"), ("missing_provider", "verification_required"),
    ("wrong_date", "verification_required"), ("network_conflict", "verification_required"),
    ("inactive", "verification_required"), ("msp", "verification_required"),
    ("secondary_gap", "verification_required"), ("unverified_reply", "verification_required"),
    ("resolved_secondary", "verification_required"), ("part_b_secondary", "verification_required"),
])
def test_verified_private_medical_coverage_needs_no_manual_scheduling_attestation(condition, expected):
    from app.insurance import prebooking_medicare

    comparison = {"status": "matched", "binding": "synthetic", "match_version": 2}
    benefits = {"active": True, "service_date_matches": True, "network_status": "in_network",
                "network_source": "clinic_library_contract"}
    source = {"payer_plan_bound": True, "rendering_provider": {"npi": RENDERING_NPI}, "location_id": "office"}
    ma = {"insurer": "Example Medicare Plans", "plan_type": "PPO", "private_coverage_checked": True}
    evidence = {"medicare_advantage": ma}
    result = {"network_status": "in_network", "coverage": {"status": "active_today"},
              "_medicare_scheduling_evidence": evidence,
              "_pricing_scope": {"comparison": comparison, "benefits": benefits, "source": source},
              "financial_gaps": ["clinic_rate"]}
    if condition in {"unknown_network", "nonparticipating"}:
        result["network_status"] = benefits["network_status"] = (
            "unknown" if condition == "unknown_network" else "out_of_network")
    elif condition == "unbound_identity":
        comparison["status"] = "review"
    elif condition == "unbound_product":
        source["payer_plan_bound"] = False
    elif condition == "missing_provider":
        source["rendering_provider"] = {}
    elif condition == "wrong_date":
        benefits["service_date_matches"] = False
    elif condition == "network_conflict":
        result["network_evidence"] = {"decision": "conflicting_network_evidence"}
    elif condition == "inactive":
        result["coverage"]["status"] = "inactive_today"
    elif condition == "msp":
        evidence["medicare_secondary"] = {"reason": "working_aged"}
    elif condition == "secondary_gap":
        result["financial_gaps"].append("secondary_coverage")
    elif condition == "unverified_reply":
        ma["private_coverage_checked"] = False
    elif condition == "resolved_secondary":
        benefits["resolved_secondary"] = "standard_medigap"
    elif condition == "part_b_secondary":
        benefits["medicare_part_b_secondary"] = True
    prebooking_medicare.apply_scheduling(result)
    scheduling = result["medicare_scheduling"]
    assert scheduling["status"] == expected
    assert scheduling["confirmation_token"] is None
    assert "clinic_rate" in result["financial_gaps"]
