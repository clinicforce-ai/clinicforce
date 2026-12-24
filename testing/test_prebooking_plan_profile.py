"""A current MA member's published product profile must agree across every candidate."""
import csv
import io
from zipfile import ZipFile

from app.insurance import prebooking_plan_identity, prebooking_public_plans

PAYER = {"displayName": "Humana"}
DAY = "2026-12-18"
RULE = {"copay_cents": 3000, "coinsurance_percent": "0", "deductible_applies": False,
        "period": "VISIT", "cost_share_sequence": "deductible_first"}


def evidence():
    def oop_row(network, period, amount):
        return {"coverageLevel": "INDIVIDUAL", "network": {"indicator": network},
                "service": {"system": "STC", "value": "30"}, "timePeriod": period, "amount": amount}
    payload = {"plans": [{"name": "HumanaChoice", "benefits": {"outOfPocket": [
        oop_row("IN_NETWORK", "CALENDAR_YEAR", "6800"),
        oop_row("IN_NETWORK", "YEAR_TO_DATE", "1773.93"),
        oop_row("IN_NETWORK", "REMAINING", "5026.07"),
        oop_row("IN_AND_OUT_OF_NETWORK", "YEAR_TO_DATE", "1773.93"),
        oop_row("IN_AND_OUT_OF_NETWORK", "REMAINING", "10126.07")]}}]}
    benefits = {"active": True, "service_date_matches": True, "accumulator_evidence": {
        "oop": {
            "in_network": {"individual": {"annual_cents": 680000, "annual_period": "calendar_year",
                "annual_source_id": "annual", "remaining_cents": 502607, "accumulated_cents": 177393,
                "evidence_ids": ["annual", "spent", "remaining"], "network_scope": "tier", "conflict": False}},
            "out_of_network": {"individual": {"annual_cents": None, "remaining_cents": 1012607,
                "accumulated_cents": 177393, "evidence_ids": ["combined_spent", "combined_remaining"],
                "network_scope": "shared_tiers", "conflict": False}},
        }}}
    return payload, {"lines": [{"code": "95908", "benefits": benefits}, {"code": "95885", "benefits": benefits.copy()}]}


def csv_file(rows):
    f = io.StringIO()
    writer = csv.DictWriter(f, fieldnames=list(rows[0]), delimiter="\t")
    writer.writeheader()
    writer.writerows(rows)
    return f.getvalue().encode("latin1")


def public_catalog(monkeypatch, second_rule=RULE, missing=False):
    products = []
    annual = []
    for number, cap in (("001", "6800.00"), ("002", "6800.00"), ("003", "6400.00")):
        base = {"pbp_a_hnumber": "H9999", "pbp_a_plan_identifier": number, "segment_id": "0"}
        products.append({**base, "pbp_a_org_marketing_name": "Humana", "pbp_a_plan_name": f"HumanaChoice H9999-{number} (PPO)",
                         "pbp_a_plan_type": "04", "pbp_a_special_need_flag": "2"})
        annual.append({**base, "pbp_d_out_pocket_amt": cap, "pbp_d_comb_max_enr_amt": "11900.00"})
    buf = io.BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr("pbp_Section_A.txt", csv_file(products))
        z.writestr("pbp_Section_D.txt", csv_file(annual if not missing else [annual[0], annual[2]]))
    monkeypatch.setattr(prebooking_public_plans, "_download", lambda *_: buf.getvalue())
    monkeypatch.setattr(prebooking_plan_identity.commercial, "plan_details", lambda _: {
        "names": ["HumanaChoice"], "medicare_ppo_evidence": "active-plan-row"})
    calls = []
    def research(identifier, *_):
        calls.append(identifier)
        rule = second_rule if identifier.endswith("002-000") else RULE
        return {"status": "rules_recovered", "plan_id": identifier, "year": "2026", "annual_deductible_cents": 0,
                "rules": {"diagnostic_office": rule}, "sources": [{"plan": identifier, "sha256": "a" * 64}]}
    monkeypatch.setattr(prebooking_public_plans, "research", research)
    return calls


def test_published_profile_requires_common_rule_across_all_matching_segments(monkeypatch):
    calls = public_catalog(monkeypatch)
    payload, estimate = evidence()
    result = prebooking_plan_identity.profile_rules(payload, estimate, PAYER, DAY)
    assert result["status"] == "rules_recovered"
    assert result["rules"]["diagnostic_office"] == RULE
    assert result["candidate_plan_ids"] == ["H9999-001-000", "H9999-002-000"]
    assert not result.get("plan_id")
    assert calls == result["candidate_plan_ids"]
    assert {s.get("plan") for s in result["sources"]} >= set(calls)


def test_profile_uses_private_calculator_evidence_not_display_only_terms(monkeypatch):
    public_catalog(monkeypatch)
    payload, estimate = evidence()
    estimate["_pricing_scope"] = {"priced_rows": {str(i): row for i, row in enumerate(estimate["lines"])}}
    estimate["lines"] = [{"code": row["code"], "benefits": {"accumulator_evidence": row["benefits"]["accumulator_evidence"]}}
                         for row in estimate["lines"]]
    assert prebooking_plan_identity.profile_rules(payload, estimate, PAYER, DAY)["status"] == "rules_recovered"


def test_published_profile_rejects_conflicting_rules_or_incomplete_candidate_catalog(monkeypatch):
    payload, estimate = evidence()
    public_catalog(monkeypatch, second_rule={**RULE, "copay_cents": 4500})
    assert prebooking_plan_identity.profile_rules(payload, estimate, PAYER, DAY)["status"] != "rules_recovered"
    public_catalog(monkeypatch, missing=True)
    assert prebooking_plan_identity.profile_rules(payload, estimate, PAYER, DAY)["status"] != "rules_recovered"


def test_published_profile_rejects_combined_scope_or_arithmetic_conflict(monkeypatch):
    calls = public_catalog(monkeypatch)
    payload, estimate = evidence()
    balance = estimate["lines"][0]["benefits"]["accumulator_evidence"]["oop"]["out_of_network"]["individual"]
    balance["network_scope"] = "tier"
    assert prebooking_plan_identity.profile_rules(payload, estimate, PAYER, DAY)["status"] != "rules_recovered"
    assert not calls


def test_procedure_specific_cap_cannot_substitute_for_general_medical_profile(monkeypatch):
    calls = public_catalog(monkeypatch)
    payload, estimate = evidence()
    payload["plans"][0]["benefits"]["outOfPocket"][-1]["service"] = {"system": "CPT", "value": "95908"}
    assert prebooking_plan_identity.profile_rules(payload, estimate, PAYER, DAY)["status"] != "rules_recovered"
    assert not calls


def test_unnamed_year_to_date_rows_in_the_same_active_named_medical_plan_complete_caps(monkeypatch):
    public_catalog(monkeypatch)
    payload, estimate = evidence()
    plan = payload["plans"][0]
    del plan["name"]
    plan["benefits"]["statuses"] = [{"status": "ACTIVE_COVERAGE", "planCoverageDescription": "HumanaChoice",
                                       "service": {"system": "STC", "value": "30"}}]
    assert prebooking_plan_identity.profile_rules(payload, estimate, PAYER, DAY)["status"] == "rules_recovered"


def test_unreadable_card_name_is_not_a_conflict_but_known_cost_share_or_wrong_name_is():
    assess = prebooking_plan_identity._card_financial_conflict
    assert not assess({"group_number": "G123"}, True, False, True, True)
    assert assess({"specialist_copay": "$0"}, True, False, True, True)
    assert assess({"specialist_copay": "$35"}, True, False, True, True)
    assert assess({"member_name": "Different Person"}, True, False, True, True)
    assert assess({"birth_date": "01/01/1970"}, True, True, True, False)


def test_later_card_evidence_preserves_agreeing_profile_and_removes_conflicting_inference():
    payload = {"_prebooking_plan_research": {"candidate_plan_ids": ["H9999-001-006"]}}
    diagnostics = {"plan_research": payload["_prebooking_plan_research"]}
    reconcile = prebooking_plan_identity.reconcile_profile_and_card
    assert reconcile(payload, {"cms_plan_id": "H9999-001"}, diagnostics) == (payload, False)
    updated, conflict = reconcile(payload, {"cms_plan_id": "H9999-002", "card_financial_conflict": True}, diagnostics)
    assert conflict
    assert updated == {"_prebooking_card_financial_conflict": True}
    assert "plan_research" not in diagnostics
    assert "_prebooking_plan_research" in payload


def test_office_deductible_is_researched_before_accepting_only_a_copay():
    from app.insurance.prebooking_financial_tools import deductible_research
    payload, estimate = evidence()
    benefits = estimate["lines"][0]["benefits"]
    benefits.update(network_status="in_network", network_source="clinic_library_contract",
                    plan_details={"medicare_ppo_evidence": "active.30"})
    estimate.update(network_status="in_network", collection={"amount_cents": 3000, "basis": "office_copay"},
                    _pricing_scope={"benefits": benefits, "comparison": {
                        "status": "matched", "binding": "synthetic", "match_version": 2},
                        "priced_rows": {"office": {"code": "99204", "benefits": {"deductible_applies": None}}}})
    assert deductible_research(estimate, {"deductible"})
    assert not deductible_research(estimate, {"clinic_rate"})
    assert not deductible_research({**estimate, "qmb_protected": True}, {"deductible"})
    benefits["plan_details"]["medicare_hmo_evidence"] = "active.other"
    assert not deductible_research(estimate, {"deductible"})
    benefits["plan_details"].pop("medicare_hmo_evidence")
    estimate["_pricing_scope"]["priced_rows"]["office"]["benefits"]["deductible_applies"] = False
    assert not deductible_research(estimate, {"deductible"})
